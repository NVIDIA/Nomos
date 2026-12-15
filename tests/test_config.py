# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Tests for configuration system.
"""

import os
import tempfile
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from nomos.config.council_catalog_store import CouncilCatalogStore, CouncilCatalogStoreError
from nomos.config.settings import (
    ChairmanConfig,
    CouncilMemberConfig,
    CouncilSettings,
    LLMBackendConfig,
    LLMProvider,
    OPAConfig,
    RedisConfig,
    ScreeningConfigurationError,
    StorageConfig,
    SystemOneConfig,
    load_config,
    load_council_catalog,
)
from nomos_runtime import DeploymentPreflightError


class TestLLMBackendConfig:
    """Tests for LLMBackendConfig."""

    def test_valid_openai_config(self):
        config = LLMBackendConfig(
            provider=LLMProvider.OPENAI,
            model="gpt-4o",
            api_key="sk-test-key",
        )
        assert config.provider == LLMProvider.OPENAI
        assert config.model == "gpt-4o"

    def test_valid_anthropic_config(self):
        config = LLMBackendConfig(
            provider=LLMProvider.ANTHROPIC,
            model="claude-sonnet-4-20250514",
            api_key="sk-ant-test",
        )
        assert config.provider == LLMProvider.ANTHROPIC

    def test_valid_nim_config(self):
        config = LLMBackendConfig(
            provider=LLMProvider.NIM,
            model="nvidia/nemotron-3-nano-30b-a3b",
            api_key="nvapi-test",
        )
        assert config.provider == LLMProvider.NIM

    def test_throughput_defaults(self):
        config = LLMBackendConfig(
            provider=LLMProvider.NV_INFERENCE,
            model="azure/anthropic/claude-sonnet-4-6",
            api_key="nvapi-test",
        )
        assert config.max_concurrent == 4
        assert config.request_timeout_seconds == 30.0
        assert config.sdk_max_retries == 0
        assert config.overload_latency_threshold_seconds == 120.0

    def test_max_concurrent_must_be_positive(self):
        with pytest.raises(ValidationError):
            LLMBackendConfig(
                provider=LLMProvider.NV_INFERENCE,
                model="m",
                api_key="k",
                max_concurrent=0,
            )

    def test_env_var_resolution(self):
        os.environ["TEST_API_KEY"] = "resolved-key"
        try:
            config = LLMBackendConfig(
                provider=LLMProvider.OPENAI,
                model="gpt-4o",
                api_key="${TEST_API_KEY}",
            )
            assert config.api_key == "resolved-key"
        finally:
            del os.environ["TEST_API_KEY"]

    def test_env_var_missing_raises(self):
        if "NONEXISTENT_KEY_12345" in os.environ:
            del os.environ["NONEXISTENT_KEY_12345"]
        with pytest.raises(ValidationError) as exc:
            LLMBackendConfig(
                provider=LLMProvider.OPENAI,
                model="gpt-4o",
                api_key="${NONEXISTENT_KEY_12345}",
            )
        assert "NONEXISTENT_KEY_12345" in str(exc.value)

    def test_temperature_bounds(self):
        with pytest.raises(ValidationError):
            LLMBackendConfig(
                provider=LLMProvider.OPENAI,
                model="gpt-4o",
                api_key="test",
                temperature=3.0,
            )


class TestCouncilMemberConfig:
    """Tests for CouncilMemberConfig."""

    def test_valid_member(self):
        member = CouncilMemberConfig(
            id="security-reviewer",
            backend="anthropic-main",
            weight=2,
            display_name="Security Reviewer",
            priorities=["Check for privilege escalation"],
        )
        assert member.id == "security-reviewer"
        assert member.weight == 2

    def test_priorities_required(self):
        with pytest.raises(ValidationError):
            CouncilMemberConfig(
                id="empty-priorities",
                backend="test",
                priorities=[],
            )

    def test_system_prompt_from_priorities(self):
        member = CouncilMemberConfig(
            id="test",
            backend="test",
            priorities=["Security first", "Check blast radius"],
            evaluation_criteria={"data_leak": "Could this leak data?"},
        )
        prompt = member.build_system_prompt()
        assert "Security first" in prompt
        assert "Check blast radius" in prompt
        assert "data_leak" in prompt
        assert "approve" in prompt.lower() or "APPROVED" in prompt
        assert "Certified executor evidence" in prompt
        assert "agent-asserted claims" in prompt

    def test_system_prompt_override(self):
        member = CouncilMemberConfig(
            id="test",
            backend="test",
            priorities=["Unused priority"],
            system_prompt_override="Custom prompt here",
        )
        assert member.build_system_prompt() == "Custom prompt here"


class TestRedisConfigDefaults:
    def test_sentinel_env_reference_parses_nodes(self, monkeypatch):
        monkeypatch.setenv("TEST_REDIS_MODE", "sentinel")
        monkeypatch.setenv("TEST_SENTINEL_NODES", "sentinel-a:26379,sentinel-b:26379")

        config = RedisConfig(
            mode="${TEST_REDIS_MODE}",
            sentinel_service_name="nomos-master",
            sentinel_nodes="${TEST_SENTINEL_NODES}",
        )

        assert config.mode == "sentinel"
        assert config.sentinel_nodes == ["sentinel-a:26379", "sentinel-b:26379"]

    def test_partial_sentinel_config_reads_nodes_from_environment(self, monkeypatch):
        monkeypatch.setenv("COUNCIL_REDIS_MODE", "sentinel")
        monkeypatch.setenv("COUNCIL_REDIS_SENTINEL_SERVICE_NAME", "nomos-master")
        monkeypatch.setenv(
            "COUNCIL_REDIS_SENTINEL_NODES",
            "sentinel-a:26379,sentinel-b:26379",
        )

        config = RedisConfig(host="")

        assert config.mode == "sentinel"
        assert config.sentinel_service_name == "nomos-master"
        assert config.sentinel_nodes == ["sentinel-a:26379", "sentinel-b:26379"]

    def test_sentinel_mode_requires_nodes(self):
        with pytest.raises(ValidationError, match="sentinel_nodes"):
            RedisConfig(mode="sentinel", sentinel_service_name="nomos-master")


class TestStorageConfig:
    """Tests for StorageConfig."""

    def test_defaults_to_redis_mode(self, monkeypatch):
        monkeypatch.delenv("COUNCIL_STORAGE_MODE", raising=False)
        monkeypatch.delenv("COUNCIL_DATABASE_URL", raising=False)
        config = StorageConfig()
        assert config.mode == "redis"
        assert config.dsn == ""
        assert config.run_migrations_on_startup is True
        assert config.append_max_retries == 5

    def test_postgres_mode_requires_dsn(self):
        with pytest.raises(ValidationError) as exc:
            StorageConfig(mode="postgres", dsn="")
        assert "COUNCIL_DATABASE_URL" in str(exc.value)

    def test_postgres_mode_with_dsn(self):
        config = StorageConfig(mode="postgres", dsn="postgresql://u:p@db:5432/nomos")
        assert config.mode == "postgres"

    def test_strict_postgres_rejects_effective_duplicate_sslmode(self, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "production")
        dsn = (
            "postgresql://u:p@db:5432/nomos?sslmode=verify-full&sslmode=require"
            "&sslrootcert=%2Fca.crt&sslcert=%2Fclient.crt&sslkey=%2Fclient.key"
        )
        with pytest.raises(ValidationError, match="sslmode=verify-full"):
            StorageConfig(mode="postgres", dsn=dsn)

    def test_strict_postgres_accepts_spaced_keyword_dsn(self, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "production")
        dsn = (
            "host = db dbname = nomos sslmode = verify-full "
            "sslrootcert = /ca.crt sslcert = /client.crt sslkey = /client.key"
        )
        config = StorageConfig(mode="postgres", dsn=dsn)
        assert config.dsn == dsn

    def test_invalid_mode_rejected(self):
        with pytest.raises(ValidationError):
            StorageConfig(mode="sqlite")

    def test_mode_resolves_env_reference(self, monkeypatch):
        monkeypatch.setenv("COUNCIL_STORAGE_MODE", "postgres")
        monkeypatch.setenv("COUNCIL_DATABASE_URL", "postgresql://u:p@db:5432/nomos")
        config = StorageConfig()
        assert config.mode == "postgres"
        assert config.dsn == "postgresql://u:p@db:5432/nomos"

    def test_council_settings_carries_storage(self):
        settings = CouncilSettings(council_id="c")
        assert settings.storage.mode == "redis"


class TestCouncilSettings:
    """Tests for CouncilSettings."""

    def test_valid_settings(self):
        settings = CouncilSettings(
            council_id="test-council",
            llm_backends={
                "test-backend": LLMBackendConfig(
                    provider=LLMProvider.OPENAI,
                    model="gpt-4o",
                    api_key="test-key",
                ),
            },
            members=[
                CouncilMemberConfig(
                    id="member-1",
                    backend="test-backend",
                    priorities=["Evaluate security"],
                ),
            ],
        )
        assert settings.council_id == "test-council"
        assert len(settings.members) == 1
        assert settings.require_auth is True

    def test_llm_retry_defaults(self):
        settings = CouncilSettings(council_id="test-council")
        assert settings.llm_max_retries == 2
        assert settings.llm_retry_budget_seconds == 40.0
        assert settings.llm_max_retry_after_seconds == 10.0

    def test_member_references_invalid_backend(self):
        with pytest.raises(ValidationError) as exc:
            CouncilSettings(
                llm_backends={
                    "real-backend": LLMBackendConfig(
                        provider=LLMProvider.OPENAI,
                        model="gpt-4o",
                        api_key="test",
                    ),
                },
                members=[
                    CouncilMemberConfig(
                        id="member-1",
                        backend="nonexistent-backend",
                        priorities=["Test"],
                    ),
                ],
            )
        assert "nonexistent-backend" in str(exc.value)

    def test_default_nat_config(self):
        settings = CouncilSettings()
        assert settings.nat.host == "localhost"
        assert settings.nat.port == 9901

    def test_default_opa_config(self):
        settings = CouncilSettings()
        assert settings.opa.enabled is True
        assert settings.opa.url == "http://localhost:8181"
        assert settings.opa.decision_path == "/v1/data/nomos/intent/decision"
        assert settings.opa.policy_id == "strict-shell"
        assert settings.opa.relaxed_bare_command_words == []
        assert settings.opa.relaxed_working_dir_prefixes == []

    def test_chairman_quorum_is_opt_in(self):
        assert ChairmanConfig().enabled is False
        assert ChairmanConfig().allow_quorum is False
        assert CouncilSettings().chairman.enabled is False
        assert CouncilSettings().chairman.allow_quorum is False
        assert ChairmanConfig(enabled=True, allow_quorum=True).allow_quorum is True

    @pytest.mark.parametrize("enabled,allow_quorum", [(False, False), (True, False), (True, True)])
    def test_chairman_valid_modes(self, enabled, allow_quorum):
        config = ChairmanConfig(enabled=enabled, allow_quorum=allow_quorum)
        assert config.enabled is enabled
        assert config.allow_quorum is allow_quorum

    @pytest.mark.parametrize(
        "chairman",
        [
            {"enabled": False, "allow_quorum": True},
            {"allow_quorum": True},
            {"enabled": "false", "allow_quorum": "true"},
        ],
    )
    def test_chairman_rejects_quorum_when_disabled(self, chairman):
        with pytest.raises(ValidationError, match=r"chairman\.allow_quorum") as exc:
            ChairmanConfig(**chairman)
        assert "chairman.allow_quorum=true requires chairman.enabled=true" in str(exc.value)
        assert "Set chairman.enabled=true" in str(exc.value)
        assert "set chairman.allow_quorum=false" in str(exc.value)

    def test_nested_chairman_rejects_quorum_when_disabled(self):
        with pytest.raises(ValidationError, match=r"chairman\.allow_quorum"):
            CouncilSettings.model_validate({"chairman": {"enabled": False, "allow_quorum": True}})

    def test_chairman_parallel_member_evaluation_defaults_on_and_can_be_disabled(self):
        assert ChairmanConfig().parallel_member_evaluation is True
        assert ChairmanConfig(parallel_member_evaluation=False).parallel_member_evaluation is False

    def test_allow_uncertified_evidence_resolves_deployment_env_var(self, monkeypatch):
        monkeypatch.delenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", raising=False)
        settings = CouncilSettings(
            allow_uncertified_evidence="${COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE:-true}"
        )
        assert settings.allow_uncertified_evidence is True

        monkeypatch.setenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", "false")
        settings = CouncilSettings(
            allow_uncertified_evidence="${COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE:-true}"
        )
        assert settings.allow_uncertified_evidence is False

    def test_allow_uncertified_evidence_default_resolves_deployment_env_var(self, monkeypatch):
        monkeypatch.delenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", raising=False)
        assert CouncilSettings().allow_uncertified_evidence is True

        monkeypatch.setenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", "false")
        assert CouncilSettings().allow_uncertified_evidence is False


class TestOPAConfig:
    def test_normalizes_package_relative_decision_path(self):
        config = OPAConfig(decision_path="nomos/intent/decision")
        assert config.decision_path == "/v1/data/nomos/intent/decision"

    def test_resolves_deployment_env_vars(self, monkeypatch):
        monkeypatch.setenv("COUNCIL_OPA_ENABLED", "true")
        monkeypatch.setenv("COUNCIL_OPA_URL", "https://opa.example.internal/")
        monkeypatch.setenv("COUNCIL_OPA_TIMEOUT_MS", "1500")
        config = OPAConfig(
            enabled="${COUNCIL_OPA_ENABLED}",
            url="${COUNCIL_OPA_URL}",
            timeout_ms="${COUNCIL_OPA_TIMEOUT_MS}",
        )
        assert config.enabled is True
        assert config.url == "https://opa.example.internal"
        assert config.timeout_ms == 1500

    def test_env_default_syntax_supports_deploy_time_defaults(self):
        config = OPAConfig(
            enabled="${MISSING_OPA_ENABLED:-true}",
            url="${MISSING_OPA_URL:-http://custom-opa:8181}",
            decision_path="${MISSING_OPA_PATH:-custom/decision}",
            policy_id="${MISSING_OPA_POLICY_ID:-git-workflow-local}",
            fail_closed="${MISSING_OPA_FAIL_CLOSED:-false}",
        )
        assert config.enabled is True
        assert config.url == "http://custom-opa:8181"
        assert config.decision_path == "/v1/data/custom/decision"
        assert config.policy_id == "git-workflow-local"
        assert config.fail_closed is False

    def test_rejects_invalid_url(self):
        with pytest.raises(ValidationError, match="http"):
            OPAConfig(url="opa:8181")

    def test_rejects_empty_policy_id(self):
        with pytest.raises(ValidationError, match="policy_id"):
            OPAConfig(policy_id=" ")

    def test_normalizes_relaxed_profile_bounds(self):
        config = OPAConfig(
            policy_id="git-workflow-local",
            relaxed_bare_command_words=["git", "gh", "git"],
            relaxed_working_dir_prefixes=["/workspace/", "/workspace/projects"],
        )
        assert config.relaxed_bare_command_words == ["gh", "git"]
        assert config.relaxed_working_dir_prefixes == [
            "/workspace",
            "/workspace/projects",
        ]

    def test_rejects_invalid_relaxed_profile_bounds(self):
        with pytest.raises(ValidationError, match="command words"):
            OPAConfig(relaxed_bare_command_words=["/usr/bin/git"])
        with pytest.raises(ValidationError, match="absolute paths"):
            OPAConfig(relaxed_working_dir_prefixes=["workspace"])


class TestRedisConfig:
    def test_defaults_resolve_deployment_env_vars(self, monkeypatch):
        monkeypatch.setenv("COUNCIL_REDIS_HOST", "redis.internal")
        monkeypatch.setenv("COUNCIL_REDIS_PASSWORD", "redis-test-password")
        monkeypatch.setenv(
            "COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY",
            "redis-integrity-test-key",
        )

        config = RedisConfig()

        assert config.host == "redis.internal"
        assert config.password == "redis-test-password"  # pragma: allowlist secret
        assert config.account_integrity_key == "redis-integrity-test-key"

    def test_defaults_preserve_dev_values_without_env(self, monkeypatch):
        monkeypatch.delenv("COUNCIL_REDIS_HOST", raising=False)
        monkeypatch.delenv("COUNCIL_REDIS_PASSWORD", raising=False)
        monkeypatch.delenv("COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY", raising=False)

        config = RedisConfig()

        assert config.host == "localhost"
        assert config.password == ""
        assert config.account_integrity_key == ""


class TestLoadConfig:
    """Tests for YAML config loading."""

    @pytest.mark.parametrize("load_path", ["standalone", "referenced", "managed"])
    def test_duplicate_screening_rules_rejected_before_overlay(self, tmp_path, load_path):
        profile = tmp_path / "council.yaml"
        profile.write_text(
            "system_one:\n"
            "  enabled: true\n"
            "  screening:\n"
            "    enabled: true\n"
            "    rules: {disclosure: {threshold: 0.9}}\n"
            "    rules: {installation: {threshold: 0.8}}\n"
        )
        catalog = tmp_path / "catalog.yaml"
        catalog.write_text("councils: {example: {config_file: council.yaml}}\n")
        duplicate_error = r"council\.yaml: duplicate YAML mapping key at line 6, column 5"
        if load_path == "managed":
            store = CouncilCatalogStore(catalog, tmp_path / "profiles")
            with pytest.raises(CouncilCatalogStoreError, match=duplicate_error):
                store.update_council_from_file("example", profile)
        else:
            with pytest.raises(ValueError, match=duplicate_error):
                load_council_catalog(str(catalog if load_path == "referenced" else profile))

    def test_council_yaml_keeps_explicit_overrides_of_merged_values(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "dev")
        monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
        settings_file = tmp_path / "council.yaml"
        settings_file.write_text(
            "defaults: &defaults {package_installation: {threshold: 0.7}}\n"
            "system_one:\n"
            "  enabled: true\n"
            "  screening:\n"
            "    enabled: true\n"
            "    rules:\n"
            "      <<: *defaults\n"
            "      package_installation: {threshold: 0.9}\n"
        )
        settings = load_config(str(settings_file))
        assert settings.system_one.screening.rules["package_installation"].threshold == 0.9

    @pytest.mark.parametrize("mode", ["shadow", "enforce"])
    def test_screening_rejects_plaintext_in_development(self, monkeypatch, mode):
        monkeypatch.delenv("NOMOS_DEPLOY_PROFILE", raising=False)
        with pytest.raises(ValidationError, match="must use https:// when screening is enabled"):
            SystemOneConfig(
                enabled=True,
                base_url="http://provider.example",
                screening={"enabled": True, "mode": mode, "rules": {"q": {"threshold": 0.8}}},
            )

    @pytest.mark.parametrize(
        ("enabled", "mode", "opa_enabled", "default_action", "action", "expect_error"),
        [
            (True, "enforce", False, "deny", "requires_human_approval", True),
            (True, "enforce", False, "requires_human_approval", None, True),
            (True, "enforce", False, "requires_human_approval", "deny", False),
            (True, "enforce", False, "deny", None, False),
            (True, "enforce", True, "deny", "requires_human_approval", False),
            (True, "shadow", False, "deny", "requires_human_approval", False),
            (False, "enforce", False, "deny", "requires_human_approval", False),
        ],
    )
    def test_enforced_human_approval_screening_requires_opa(
        self, enabled, mode, opa_enabled, default_action, action, expect_error
    ):
        config = {
            "opa": {"enabled": opa_enabled},
            "system_one": {
                "enabled": True,
                "api_key": "fixture-model-key",  # pragma: allowlist secret
                "screening": {
                    "enabled": enabled,
                    "mode": mode,
                    "default_action": default_action,
                    "rules": {"package_installation": {"threshold": 0.8, "action": action}},
                },
            },
        }
        settings = CouncilSettings.model_validate(config)
        if expect_error:
            with pytest.raises(ScreeningConfigurationError, match=r"opa\.enabled must be true"):
                settings.validate_screening_readiness()
        else:
            settings.validate_screening_readiness()

    def test_load_valid_yaml(self):
        config_data = {
            "council_id": "yaml-council",
            "require_justification": True,
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "test-key-direct",
                },
            },
            "members": [
                {
                    "id": "reviewer-1",
                    "backend": "test-backend",
                    "priorities": ["Evaluate security implications"],
                },
            ],
            "nat": {
                "host": "0.0.0.0",  # noqa: S104
                "port": 8080,
            },
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.council_id == "yaml-council"
        assert settings.nat.port == 8080
        assert len(settings.members) == 1
        assert settings.members[0].id == "reviewer-1"

        os.unlink(f.name)

    def test_parallel_member_evaluation_round_trips_through_yaml(self):
        config_data = {
            "council_id": "parallel-yaml",
            "require_auth": False,
            "llm_backends": {},
            "members": [],
            "chairman": {"parallel_member_evaluation": False},
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.chairman.parallel_member_evaluation is False
        assert settings.model_dump()["chairman"]["parallel_member_evaluation"] is False
        os.unlink(f.name)

    @pytest.mark.parametrize(
        "relative_path",
        [
            "configs/council.yaml",
            "deploy/kubernetes/nomos/files/council/council.yaml",
        ],
    )
    def test_parallel_member_evaluation_enabled_in_supported_yaml_mirrors(self, relative_path):
        repository_root = Path(__file__).resolve().parents[1]
        config = yaml.safe_load((repository_root / relative_path).read_text())

        assert config["chairman"]["parallel_member_evaluation"] is True

    @pytest.mark.parametrize("loader", [load_config, load_council_catalog])
    @pytest.mark.parametrize(
        "enabled,allow_quorum", [(False, False), (False, True), (True, False), (True, True)]
    )
    def test_load_chairman_modes(self, tmp_path, monkeypatch, loader, enabled, allow_quorum):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "development")
        path = tmp_path / "council.yaml"
        path.write_text(
            yaml.safe_dump({"chairman": {"enabled": enabled, "allow_quorum": allow_quorum}})
        )
        if allow_quorum and not enabled:
            with pytest.raises(ValidationError, match=r"chairman\.allow_quorum"):
                loader(str(path))
        else:
            loaded = loader(str(path))
            settings = loaded if isinstance(loaded, CouncilSettings) else loaded.get()
            assert settings.chairman.enabled is enabled
            assert settings.chairman.allow_quorum is allow_quorum

    @pytest.mark.parametrize("loader", [load_config, load_council_catalog])
    @pytest.mark.parametrize("use_reference", [False, True])
    def test_load_catalog_rejects_merged_disabled_quorum(
        self, tmp_path, monkeypatch, loader, use_reference
    ):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "development")
        base = {"chairman": {"enabled": True, "allow_quorum": True}}
        override = {"chairman": {"enabled": False}}
        catalog = {"default_council_id": "sample", "councils": {"sample": override}}
        if use_reference:
            (tmp_path / "profile.yaml").write_text(yaml.safe_dump(base))
            override["config_file"] = "profile.yaml"
        else:
            catalog["shared"] = base
        path = tmp_path / "catalog.yaml"
        path.write_text(yaml.safe_dump(catalog))
        with pytest.raises(ValidationError, match=r"chairman\.allow_quorum"):
            loader(str(path))

    def test_load_nonexistent_file(self):
        with pytest.raises(FileNotFoundError):
            load_config("/nonexistent/path/config.yaml")

    def test_load_single_council_as_catalog(self):
        config_data = {
            "council_id": "single-council",
            "require_auth": False,
            "llm_backends": {},
            "members": [],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            catalog = load_council_catalog(f.name)

        assert catalog.default_council_id == "single-council"
        assert sorted(catalog.councils) == ["single-council"]

        os.unlink(f.name)

    def test_load_config_dev_profile_preserves_current_defaults(self, monkeypatch):
        monkeypatch.delenv("NOMOS_DEPLOY_PROFILE", raising=False)
        config_data = {
            "council_id": "dev-council",
            "allow_uncertified_evidence": True,
            "redis": {
                "password": "nomos-dev",  # pragma: allowlist secret
                "account_integrity_key": "",
            },
            "nat": {"host": "0.0.0.0"},  # noqa: S104
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "",
                }
            },
            "members": [
                {
                    "id": "reviewer",
                    "backend": "test-backend",
                    "priorities": ["review"],
                }
            ],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.council_id == "dev-council"
        os.unlink(f.name)

    def test_load_config_alpha_profile_rejects_unsafe_defaults(self, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
        monkeypatch.delenv("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", raising=False)
        config_data = {
            "council_id": "alpha-council",
            "allow_uncertified_evidence": True,
            "redis": {
                "password": "nomos-dev",  # pragma: allowlist secret
                "account_integrity_key": "",
            },
            "nat": {"host": "0.0.0.0"},  # noqa: S104
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "",
                }
            },
            "members": [
                {
                    "id": "reviewer",
                    "backend": "test-backend",
                    "priorities": ["review"],
                }
            ],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            with pytest.raises(DeploymentPreflightError) as exc:
                load_config(f.name)

        assert exc.value.issues == (
            "redis.password uses a known development default",
            "redis.account_integrity_key is required",
            "llm_backends.test-backend.api_key is required",
            "nat.host must not bind publicly",
        )
        os.unlink(f.name)

    def test_load_config_alpha_profile_allows_explicit_public_bind_override(self, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
        monkeypatch.setenv("NOMOS_ALPHA_ALLOW_PUBLIC_BIND", "true")
        config_data = {
            "council_id": "alpha-council",
            "allow_uncertified_evidence": True,
            "redis": {
                "password": "generated-redis-password",  # pragma: allowlist secret
                "account_integrity_key": "generated-account-integrity-key",
            },
            "nat": {"host": "0.0.0.0"},  # noqa: S104
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "configured-api-key",  # pragma: allowlist secret
                }
            },
            "members": [
                {
                    "id": "reviewer",
                    "backend": "test-backend",
                    "priorities": ["review"],
                }
            ],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.nat.host == "0.0.0.0"  # noqa: S104
        os.unlink(f.name)

    def test_load_config_alpha_profile_accepts_safe_values(self, monkeypatch):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
        config_data = {
            "council_id": "alpha-council",
            "allow_uncertified_evidence": True,
            "redis": {
                "password": "generated-redis-password",  # pragma: allowlist secret
                "account_integrity_key": "generated-account-integrity-key",
            },
            "nat": {"host": "127.0.0.1"},
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "configured-api-key",  # pragma: allowlist secret
                }
            },
            "members": [
                {
                    "id": "reviewer",
                    "backend": "test-backend",
                    "priorities": ["review"],
                }
            ],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.council_id == "alpha-council"
        os.unlink(f.name)

    def test_load_config_alpha_profile_uses_env_default_for_omitted_evidence_flag(
        self, monkeypatch
    ):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
        monkeypatch.setenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", "false")
        config_data = {
            "council_id": "alpha-council",
            "redis": {
                "password": "generated-redis-password",  # pragma: allowlist secret
                "account_integrity_key": "generated-account-integrity-key",
            },
            "nat": {"host": "127.0.0.1"},
            "llm_backends": {
                "test-backend": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key": "configured-api-key",  # pragma: allowlist secret
                }
            },
            "members": [
                {
                    "id": "reviewer",
                    "backend": "test-backend",
                    "priorities": ["review"],
                }
            ],
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            settings = load_config(f.name)

        assert settings.allow_uncertified_evidence is False
        os.unlink(f.name)

    def test_load_multi_council_catalog_merges_shared_config(self):
        config_data = {
            "default_council_id": "council-a",
            "shared": {
                "require_auth": False,
                "require_council_membership": True,
                "llm_backends": {
                    "test-backend": {
                        "provider": "openai",
                        "model": "gpt-4o",
                        "api_key": "test-key-direct",
                    },
                },
            },
            "councils": {
                "council-a": {
                    "members": [
                        {
                            "id": "member-a",
                            "backend": "test-backend",
                            "priorities": ["Evaluate dev risk"],
                        },
                    ],
                },
                "council-b": {
                    "members": [
                        {
                            "id": "member-b",
                            "backend": "test-backend",
                            "priorities": ["Evaluate prod risk"],
                        },
                    ],
                },
            },
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            catalog = load_council_catalog(f.name)

        assert catalog.default_council_id == "council-a"
        assert sorted(catalog.councils) == ["council-a", "council-b"]
        assert catalog.get("council-b").council_id == "council-b"
        assert catalog.get("council-b").members[0].id == "member-b"
        assert "test-backend" in catalog.get("council-b").llm_backends

        os.unlink(f.name)

    def test_load_multi_council_catalog_keeps_per_council_opa_profiles(self):
        config_data = {
            "default_council_id": "strict-council",
            "shared": {
                "require_auth": False,
                "llm_backends": {},
                "members": [],
                "opa": {
                    "enabled": True,
                    "policy_id": "strict-shell",
                },
            },
            "councils": {
                "strict-council": {},
                "git-council": {
                    "opa": {
                        "policy_id": "git-workflow-local",
                        "relaxed_working_dir_prefixes": ["/workspace/projects"],
                    },
                },
            },
        }

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(config_data, f)
            f.flush()
            catalog = load_council_catalog(f.name)

        assert catalog.get("strict-council").opa.policy_id == "strict-shell"
        git_opa = catalog.get("git-council").opa
        assert git_opa.policy_id == "git-workflow-local"
        assert git_opa.relaxed_working_dir_prefixes == ["/workspace/projects"]

        os.unlink(f.name)

    def test_load_multi_council_catalog_with_config_file_refs(self):
        council_a = {
            "council_id": "council-a",
            "require_auth": False,
            "llm_backends": {},
            "members": [],
        }
        council_b = {
            "council_id": "council-b",
            "require_auth": False,
            "llm_backends": {},
            "members": [],
        }

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.yaml"), "w") as f:
                yaml.dump(council_a, f)
            with open(os.path.join(tmp, "b.yaml"), "w") as f:
                yaml.dump(council_b, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump(
                    {
                        "default_council_id": "council-a",
                        "councils": {
                            "council-a": {"config_file": "a.yaml"},
                            "council-b": {"config_file": "b.yaml"},
                        },
                    },
                    f,
                )

            catalog = load_council_catalog(catalog_path)

        assert catalog.default_council_id == "council-a"
        assert sorted(catalog.councils) == ["council-a", "council-b"]
        assert catalog.get("council-b").council_id == "council-b"

    def test_load_catalog_alpha_profile_uses_redis_env_defaults_for_omitted_fields(
        self, monkeypatch
    ):
        monkeypatch.setenv("NOMOS_DEPLOY_PROFILE", "alpha")
        monkeypatch.setenv("COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE", "false")
        monkeypatch.setenv("COUNCIL_REDIS_PASSWORD", "redis-test-password")
        monkeypatch.setenv(
            "COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY",
            "redis-integrity-test-key",
        )

        council_a = {
            "council_id": "council-a",
            "enabled": False,
            "require_auth": False,
            "llm_backends": {},
            "members": [],
            "redis": {"host": ""},
            "nat": {"host": "127.0.0.1"},
        }

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.yaml"), "w") as f:
                yaml.dump(council_a, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump(
                    {
                        "default_council_id": "council-a",
                        "councils": {"council-a": {"config_file": "a.yaml"}},
                    },
                    f,
                )

            catalog = load_council_catalog(catalog_path)

        redis_password = catalog.get("council-a").redis.password
        assert redis_password == "redis-test-password"  # pragma: allowlist secret
        assert catalog.get("council-a").redis.account_integrity_key == "redis-integrity-test-key"

    def test_catalog_level_nat_overrides_profile_listener_fields(self):
        council_a = {
            "council_id": "council-a",
            "require_auth": False,
            "llm_backends": {},
            "members": [],
            "nat": {"host": "127.0.0.1", "port": 9911, "server_name": "Standalone"},
        }

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.yaml"), "w") as f:
                yaml.dump(council_a, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump(
                    {
                        "default_council_id": "council-a",
                        "nat": {
                            "host": "0.0.0.0",  # noqa: S104
                            "port": 9901,
                            "server_name": "Shared MCP",
                        },
                        "councils": {"council-a": {"config_file": "a.yaml"}},
                    },
                    f,
                )

            catalog = load_council_catalog(catalog_path)

        assert catalog.get("council-a").nat.host == "0.0.0.0"  # noqa: S104
        assert catalog.get("council-a").nat.port == 9901
        assert catalog.get("council-a").nat.server_name == "Shared MCP"


class TestMemberOverrides:
    """``member_overrides`` changes inherited members by id."""

    @staticmethod
    def base():
        first = {"id": "first", "backend": "b", "priorities": ["p1"]}
        first["evaluation_criteria"] = {"a": "A"}
        return {
            "council_id": "base",
            "require_auth": False,
            "llm_backends": {"b": {"provider": "openai", "model": "gpt-4o", "api_key": ""}},
            "members": [
                first,
                {"id": "second", "backend": "b", "priorities": ["p2"]},
                {"id": "third", "backend": "b", "priorities": ["p3"]},
            ],
        }

    def load(self, entry):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "base.yaml"), "w") as f:
                yaml.dump(self.base(), f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump({"councils": {"derived": entry}}, f)
            return load_council_catalog(catalog_path).get("derived")

    def test_override_merges_into_member_and_keeps_order(self):
        settings = self.load(
            {
                "config_file": "base.yaml",
                "council_id": "derived",
                "member_overrides": [
                    {"id": "second", "priorities": ["p2", "extra"]},
                    {"id": "first", "evaluation_criteria": {"b": "B"}},
                ],
            }
        )
        assert [m.id for m in settings.members] == ["first", "second", "third"]
        first, second, third = settings.members
        assert first.priorities == ["p1"]
        assert first.evaluation_criteria == {"a": "A", "b": "B"}
        assert second.priorities == ["p2", "extra"]
        assert third.priorities == ["p3"]
        assert all(m.backend == "b" for m in settings.members)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ([{"id": "missing", "priorities": []}], "unknown ids"),
            ([{"id": "first"}, {"id": "first"}], "repeats id"),
            ([{"priorities": []}], "need a string id"),
            ({"id": "first"}, "must be a list"),
        ],
    )
    def test_invalid_overrides_are_rejected(self, overrides, message):
        entry = {"config_file": "base.yaml", "council_id": "derived", "member_overrides": overrides}
        with pytest.raises(ValueError, match=message):
            self.load(entry)

    def test_replacement_members_cannot_be_combined_with_overrides(self):
        entry = {
            "config_file": "base.yaml",
            "council_id": "derived",
            "members": [{"id": "replacement", "backend": "b"}],
            "member_overrides": [{"id": "replacement"}],
        }
        with pytest.raises(ValueError, match="cannot combine members with member_overrides"):
            self.load(entry)

    def test_override_of_a_repeated_inherited_id_is_rejected(self):
        base = self.base()
        base["members"].append({"id": "first", "backend": "b", "priorities": ["p4"]})
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "base.yaml"), "w") as f:
                yaml.dump(base, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            entry = {"config_file": "base.yaml", "member_overrides": [{"id": "first"}]}
            with open(catalog_path, "w") as f:
                yaml.dump({"councils": {"derived": entry}}, f)
            with pytest.raises(ValueError, match="repeat in the inherited file"):
                load_council_catalog(catalog_path)

    def test_overrides_need_an_inherited_file(self):
        entry = {**self.base(), "council_id": "derived", "member_overrides": [{"id": "first"}]}
        with pytest.raises(ValueError, match="requires config_file"):
            self.load(entry)

    def test_overrides_in_a_single_council_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "council.yaml")
            with open(path, "w") as f:
                yaml.dump({**self.base(), "member_overrides": [{"id": "first"}]}, f)
            with pytest.raises(ValueError, match="requires a councils entry with config_file"):
                load_config(path)

    def test_overrides_inside_the_referenced_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "base.yaml"), "w") as f:
                yaml.dump({**self.base(), "member_overrides": [{"id": "first"}]}, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump({"councils": {"derived": {"config_file": "base.yaml"}}}, f)
            with pytest.raises(ValueError, match="cannot contain member_overrides"):
                load_council_catalog(catalog_path)

    def test_a_referenced_catalog_is_rejected(self):
        nested = {"councils": {"inner": {**self.base(), "member_overrides": [{"id": "first"}]}}}
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "base.yaml"), "w") as f:
                yaml.dump(nested, f)
            catalog_path = os.path.join(tmp, "catalog.yaml")
            with open(catalog_path, "w") as f:
                yaml.dump({"councils": {"derived": {"config_file": "base.yaml"}}}, f)
            with pytest.raises(ValueError, match="single-council file, not a catalog"):
                load_council_catalog(catalog_path)


class TestUnenforcedSecurityControls:
    """Config may not claim a security control the runtime does not apply.

    These keys were accepted and silently ignored by earlier revisions. Removing
    them from the models is not enough on its own: Pydantic's default
    ``extra="ignore"`` would keep dropping them in silence, which is the same
    false sense of security the executor guards against in
    ``executors/docker/config.py::_validate_unimplemented_fields``.
    """

    @pytest.mark.parametrize(
        "key,value",
        [
            ("require_mfa", True),
            ("require_cryptographic_auth", True),
            ("allowed_environments", ["prod"]),
            ("max_risk_level", "low"),
            ("auto_approve_patterns", ["^ls "]),
            ("cooldown_seconds", 30),
        ],
    )
    def test_member_level_unenforced_control_blocks_startup(self, key, value):
        member = {
            "id": "reviewer",
            "backend": "b",
            "priorities": ["safety"],
            key: value,
        }
        with pytest.raises(ValidationError) as exc:
            CouncilMemberConfig.model_validate(member)
        rendered = str(exc.value)
        assert key in rendered
        assert "not enforced" in rendered

    @pytest.mark.parametrize(
        "key,value",
        [
            ("audit", {"webhook_url": "https://siem.example.com/hook"}),
            ("agent_auth", {"require_agent_signatures": True}),
        ],
    )
    def test_council_level_unenforced_block_blocks_startup(self, key, value):
        with pytest.raises(ValidationError) as exc:
            CouncilSettings.model_validate({"council_id": "c", key: value})
        rendered = str(exc.value)
        assert key in rendered
        assert "not enforced" in rendered

    def test_unrelated_extra_keys_still_load(self):
        """The guard names specific keys; it is not a blanket extra="forbid"."""
        settings = CouncilSettings.model_validate({"council_id": "council-x", "some_future_key": 1})
        assert settings.council_id == "council-x"

    def test_a_member_without_those_keys_is_unaffected(self):
        member = CouncilMemberConfig.model_validate(
            {"id": "reviewer", "backend": "b", "priorities": ["safety"]}
        )
        assert member.id == "reviewer"


@pytest.mark.parametrize("value", [None, "", "false", "true"])
def test_redis_hostname_verification_env_fallback(monkeypatch, value):
    monkeypatch.delenv("TEST_REDIS_VERIFY_HOSTNAME", raising=False)
    if value is not None:
        monkeypatch.setenv("TEST_REDIS_VERIFY_HOSTNAME", value)
    config = RedisConfig(
        tls="${TEST_REDIS_TLS_UNSET}",
        tls_verify_hostname="${TEST_REDIS_VERIFY_HOSTNAME}",
    )
    assert config.tls is False
    assert config.tls_verify_hostname is (value != "false")


@pytest.mark.parametrize("pair", [("server", "nat"), ("server", "mcp"), ("mcp", "nat")])
def test_conflicting_server_config_aliases_rejected_consistently(tmp_path, pair):
    k1, k2 = pair
    payload = {
        "council_id": "council-a",
        "require_auth": False,
        "llm_backends": {},
        "members": [],
        k1: {"port": 9902},
        k2: {"port": 9903},
    }
    # 1. Direct CouncilSettings construction
    with pytest.raises(ValidationError, match="multiple server config sections"):
        CouncilSettings.model_validate(payload)

    # 2. Single-council load_council_catalog
    single_path = tmp_path / "single.yaml"
    single_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match="multiple server config sections"):
        load_council_catalog(str(single_path))

    # 3. Multi-council load_council_catalog (catalog-level & council-level)
    multi_path = tmp_path / "multi.yaml"
    multi_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                k1: {"port": 9902},
                k2: {"port": 9903},
                "councils": {"council-a": {"require_auth": False}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="multiple server config sections"):
        load_council_catalog(str(multi_path))

    # 4. Multi-council load_council_catalog with conflict inside a council entry only
    council_level_path = tmp_path / "multi-council-entry.yaml"
    council_level_path.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {
                    "council-a": {
                        "require_auth": False,
                        k1: {"port": 9902},
                        k2: {"port": 9903},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="multiple server config sections"):
        load_council_catalog(str(council_level_path))


def test_single_council_null_server_alias_falls_back_to_nat(tmp_path) -> None:
    """Explicit null `server:` must not shadow populated legacy `nat:` config."""
    raw = {
        "council_id": "council-null-alias",
        "require_auth": False,
        "llm_backends": {},
        "members": [],
        "server": None,
        "nat": {"host": "127.0.0.1", "port": 9905},
    }
    direct = CouncilSettings.model_validate(raw)
    assert direct.server.host == "127.0.0.1"
    assert direct.server.port == 9905
    assert raw["server"] is None

    single_path = tmp_path / "single-null-server.yaml"
    single_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    loaded = load_council_catalog(str(single_path))
    assert loaded.get("council-null-alias").server.host == "127.0.0.1"
    assert loaded.get("council-null-alias").server.port == 9905


def test_catalog_entry_nat_null_resets_profile_server_while_sibling_null_ignored(tmp_path) -> None:
    """`nat: null` in a referenced catalog entry resets profile server before catalog server."""
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump(
            {
                "council_id": "council-a",
                "require_auth": False,
                "llm_backends": {},
                "members": [],
                "server": {"port": 9905},
            }
        ),
        encoding="utf-8",
    )

    reset_catalog = tmp_path / "catalog-reset.yaml"
    reset_catalog.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "nat": {"host": "127.0.0.1"},
                "councils": {
                    "council-a": {
                        "config_file": "profile.yaml",
                        "nat": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded_reset = load_council_catalog(str(reset_catalog))
    assert loaded_reset.get("council-a").server.host == "127.0.0.1"
    assert loaded_reset.get("council-a").server.port == 9901

    sibling_catalog = tmp_path / "catalog-sibling-null.yaml"
    sibling_catalog.write_text(
        yaml.safe_dump(
            {
                "default_council_id": "council-a",
                "councils": {
                    "council-a": {
                        "config_file": "profile.yaml",
                        "server": None,
                        "nat": {"port": 9902},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded_sibling = load_council_catalog(str(sibling_catalog))
    assert loaded_sibling.get("council-a").server.port == 9902
