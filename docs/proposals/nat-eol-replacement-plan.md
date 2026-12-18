<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# NeMo Agent Toolkit (NAT) EOL Replacement Plan

**Base Branch:** `upstream/develop` (`d5033be4`)
**Review Branch / Worktree:** `plan/nat-eol-replacement`
**Status:** Committee Review Complete — Ready for Architectural Sign-Off

---

## 1. Executive Summary & Committee Verdict

### What NAT Actually Does in Nomos Today
An exhaustive audit of the Nomos codebase reveals that **NVIDIA NeMo Agent Toolkit (`nvidia-nat[mcp]==1.9.0`) is used solely as a thin MCP Streamable-HTTP wrapper and CLI launcher (`nat mcp serve`)**, not as an agent framework, LLM client, or workflow engine:

- Out of the entire runtime codebase under `nomos/`, **only two files import `nat.*`**: [`nomos/nat/plugin.py`](../../nomos/nat/plugin.py) (18 `@register_function` wrappers + `FunctionBaseConfig` models) and [`nomos/nat/stateless_worker.py`](../../nomos/nat/stateless_worker.py) (subclassing `MCPFrontEndPluginWorker` and monkeypatching `SessionManager` to work around NAT's stateful defaults, hardcoded concurrency limit, and unredacted credential logging).
- The remaining nine modules in `nomos/nat/` (~6,500+ lines across `functions.py`, `registry.py`, `workflow_runtime.py`, `review_audit.py`, `delivery_trace.py`, `telemetry_sink.py`, `dependency_errors.py`, `run.py`, and `__init__.py`) are **pure Nomos council domain and runtime code** with zero `nvidia-nat` imports.
- NAT already delegates actual MCP HTTP serving underneath `MCPFrontEndPluginWorker` to the official `mcp` Python SDK (`mcp>=1.28.1,<2`), which Nomos already depends on directly in `nomos/nat/stateless_worker.py`, `nomos/nat/delivery_trace.py`, `nomos/grpc/mcp_client.py`, `demo/server/council.py`, and `integrations/nemo-relay/`.

### Recommended Target Architecture
Replace `nvidia-nat[mcp]` with a direct, Lakos-levelized implementation built on the official `mcp` SDK's **`mcp.server.lowlevel.Server` + `StreamableHTTPSessionManager` + Starlette + Uvicorn**, while splitting `nomos/nat/` cleanly by architectural responsibility:

1. **`nomos/service/` (Levels 5–7 — Transport-Neutral Council Application Layer):** Moves `CouncilService`, `CouncilRegistry`, tool I/O schemas, certified-evidence verification, Tier-1b consolidated audit, `WorkflowRuntime`, `CouncilTelemetryPublisher`, catalog management auth, and the interactive CLI runner (`run.py`) out of `nomos/nat/`, with zero imports from `mcp`, `starlette`, `uvicorn`, or `nat`.
2. **`nomos/mcp_server/` (Levels 8–12 — Streamable-HTTP MCP Adapter):** Directly owns the MCP server (`stateless=True`, `json_response=False` SSE), ASGI security middleware (`BodySizeLimitMiddleware`, `StrictJsonRpcMiddleware`, `TransportSecuritySettings`), `RedactCredentials`, `DeliveryASGI` + handler observers, per-tool concurrency caps (`COUNCIL_WORKFLOW_MAX_CONCURRENCY`, default `8`, `0` opt-in), Starlette `lifespan` drain ordering, and compatibility `GET /debug/tools/list` + `GET /healthz`.

> **Critical Committee Verdict — Why `mcp.server.lowlevel.Server` instead of `FastMCP`:**
> Inspecting the `mcp` SDK internals showed that `FastMCP`'s `func_metadata()` wrapper flattens/rebuilds tool parameter signatures with `pydantic.create_model()`, which strips `AuthorizeInput`'s `DuplicateSafeJsonModel`, `field_validator("rollback_plan")`, and `model_validator`s (`infer_structured_api_version`, `validate_operation_shape`). `FastMCP` also calls `logging.basicConfig()` and forces `127.0.0.1` DNS-rebinding middleware unless overridden. Using `mcp.server.lowlevel.Server` directly with `_public_input_schema(spec.input_model)` (preserving exact legacy top-level keys `{"$defs", "properties", "required", "title", "type"}` without top-level `"oneOf"`, matching NAT 1.9.0's public schema) and `@server.call_tool(validate_input=False)` + `InputModel.model_validate(arguments)` preserves **100% wire, schema, validator, `outputSchema`/`structuredContent.result`, and error-payload parity** without wrapper hacks.

### Key Wins & Risk Summary

| Dimension | Impact of Replacing NAT |
|---|---|
| **Security & CVE Posture** | Unlocks `cryptography>=50.0.0` (eliminating `nvidia-nat-core`'s `<49` cap and resolving `CVE-2026-69247`, `CVE-2026-69249`, `GHSA-537c-gmf6-5ccf` in `nomos` and `deploy/assurance/requirements.lock`). Eliminates NAT's unauthenticated `/debug/tools/call/*` surface and closes the duplicate JSON object member gap on raw `POST /mcp` bodies. |
| **Supply Chain & Image Size** | Drops **38–41 packages** and **40.08–41.31 MiB of compressed wheels** (~120–160+ MiB unpacked `site-packages`) from the Council Docker image (87 → 46–49 packages), removing unused `numpy` (18.2 MiB), `pandas` (13.6 MiB), `networkx` (2.0 MiB), runtime `pip` (1.8 MiB), `pymilvus`, `authlib`, `joserfc`, `orjson`, and `soupsieve`. |
| **Engineering Simplicity** | Eliminates monkeypatching (`_nat_mcp_worker.SessionManager = _SizedSessionManager`), `configs/council_nat_workflow.yaml` boilerplate, and the upward domain-to-transport cycle (`functions.py` importing `delivery_trace.py`). |
| **Parallelism & Latency** | Removes per-request sync disk/YAML/SHA-256 stalls in `CouncilRegistry` (stat-gated hot-reload with `st_ctime_ns` + consistent snapshot commit), drops NAT `SessionManager` runner overhead (keeping default `COUNCIL_WORKFLOW_MAX_CONCURRENCY=8`, `0` opt-in, pending matched benchmark evidence), enables `uvicorn[standard]` (`uvloop`+`httptools`), pools `httpx.AsyncClient` in internal MCP clients, widens `WorkflowRuntime` reads + per-`intent_id` concurrent writes, and adds bounded concurrent certified-evidence store checks with cancel-and-drain + deterministic input-order errors. |
| **Effort & Rollout Risk** | **Medium / Low-Risk via 4 incremental PR waves.** Wire consumers (`monitor`, `council-grpc`, `demo`, `assurance`, `executors`, `integrations/nemo-relay`) require zero protocol changes (aside from fixing a pre-existing `/debug/tools/call` gap in `monitor/server/ledger_api.py` for `service` mode). Note: `.venv` in the local workspace has `mcp==1.27.0` while `uv.lock` pins `mcp==1.29.1`, so Wave 2+ parity tests must run against `mcp==1.29.1` in CI. |

---

## 2. Complete Inventory of NAT Touchpoints

All file paths and line numbers below were verified against `upstream/develop` (`d5033be4`) inside the review worktree.

### 2.1 Runtime Code (`nomos/`)

Only `nomos/nat/plugin.py` and `nomos/nat/stateless_worker.py` import `nat.*`. All other references in `nomos/` are pure domain modules housed under `nomos/nat/`, config keys, or comments.

| File & Lines | Coupling Type | NAT Symbols / Usage | Action Required |
|---|---|---|---|
| `nomos/nat/plugin.py:22-24, 33-224, 348-821` | **Direct `nat.*` import & plugin** | `nat.builder.builder.Builder`, `nat.cli.register_workflow.register_function`, `nat.data_models.function.FunctionBaseConfig`; registers 18 `council_*` functions + `_management_token_error` (`L302-335`) + `_read_in_thread` (`L279-285`). | Extract `_management_token_error` / catalog store helpers to `nomos/service/management.py`; move 18 tool bindings to `nomos/mcp_server/tools.py`; delete `plugin.py` in Wave 4. |
| `nomos/nat/stateless_worker.py:34-37, 45-248` | **Direct `nat.*` import & monkeypatch** | Subclasses `MCPFrontEndPluginWorker` and `SessionManager` (`_SizedSessionManager`), monkeypatches `_nat_mcp_worker.SessionManager`, attaches `RedactCredentials` to `nat.builder.function` and `nat.runtime.runner` (`L181`), sets `mcp.settings.stateless_http = True` (`L231`), installs `DeliveryASGI` + observers. | Move `RedactCredentials` + `workflow_max_concurrency()` to `nomos/mcp_server/security.py`; replace worker with native `StreamableHTTPSessionManager` + Starlette app in `nomos/mcp_server/app.py`; delete `stateless_worker.py` in Wave 4. |
| `nomos/nat/functions.py:1-5494` | **Domain logic housed in `nomos/nat/`** | Zero `nat.*` imports. Contains `CouncilService`, 18 tool I/O Pydantic models, certified-evidence checks, OPA/System One filters, `CouncilTelemetryPublisher`, `_is_duplicate_review_violation`, `build_denial_guidance`. **Cycle hazard:** `L3400-3402` imports `nomos.nat.delivery_trace.observe_authorize_output`. | Split into `nomos/service/{schemas,evidence,telemetry,council_service}.py` (Level 5–6); inject `on_authorize_output` callback instead of importing `delivery_trace`. |
| `nomos/nat/registry.py:1-420` | **Domain logic housed in `nomos/nat/`** | Zero `nat.*` imports. `CouncilRegistry`, `request_scope()`, `_catalog_fingerprint()`, `get_registry()`. Keeps `os.path.abspath` unresolved (`L409-413`) for K8s ConfigMap `..data` rotation. | Move to `nomos/service/registry.py` (Level 7). |
| `nomos/nat/workflow_runtime.py:1-189` | **Domain logic housed in `nomos/nat/`** | Zero `nat.*` imports. `WorkflowRuntime` + `drain()`. | Move to `nomos/service/workflow_runtime.py` (Level 5). |
| `nomos/nat/review_audit.py:1-71` | **Domain logic housed in `nomos/nat/`** | Zero `nat.*` imports. `build_intent_review_ledger_payload()`. | Move to `nomos/service/audit.py` (Level 5). |
| `nomos/nat/delivery_trace.py:1-411` | **MCP transport tracer** | Zero `nat.*` imports; uses `mcp.server.lowlevel.server.request_ctx` (`L348, 391`) and `mcp.types` (`L374`). **Trap (`L81-86`):** `source_hash` hashes `delivery_trace.py`, `stateless_worker.py`, `functions.py` relative to `Path(__file__).parent`. | Move to `nomos/mcp_server/delivery_trace.py` (Level 8); update `source_hash` paths and generalize `install_handler_observers` (`getattr(server, "_mcp_server", server)`). |
| `nomos/nat/telemetry_sink.py:1-59` | **Telemetry adapter** | Zero `nat.*` imports. `RedisTelemetrySink`. | Move to `nomos/service/telemetry.py` (Level 5). |
| `nomos/nat/dependency_errors.py:1-31` | **Transport error types** | Zero `nat.*` imports. `DependencyUnavailableError`, `DEPENDENCY_TRANSPORT_ERRORS`. | Move to `nomos/service/errors.py` (Level 5). |
| `nomos/nat/run.py:1-117` | **Standalone CLI REPL** | Zero `nat.*` imports. Interactive `CouncilService` stdin session. | Move to `nomos/service/cli.py` (Level 7); update references in `council.yaml`. |
| `nomos/nat/__init__.py` | **Package init** | Package marker. | Delete with `nomos/nat/` in Wave 4. |
| `nomos/config/settings.py:270-287, 1431, 1586, 1613-1696, 1742-1744` | **Config schema (`NATConfig`)** | `NATConfig` (`host`, `port`, `transport`, `server_name`), `CouncilSettings.nat`, `BindCheck("nat.host", ...)`, `_normalize_catalog_council_runtime`. | Rename `NATConfig` -> `MCPServerConfig` (`server` field) and retain `nat:` as a backward-compatible YAML/Pydantic alias. |
| `nomos/__init__.py:8` | **Docstring** | `"Built on NVIDIA NeMo Agent Toolkit."` | Update docstring to describe native MCP server. |
| `nomos/grpc/mcp_client.py:81` | **Docstring** | `"used by NAT/MCP council tools"` | Update comment (`"MCP council tools"`). |
| `nomos/level_0/types/intent.py:177` | **Comment** | `"in NAT inputs"` | Update comment (`"in MCP/gRPC inputs"`). |

### 2.2 Packaging, Supply-Chain, CI & Docker

| File & Lines | Coupling Type | Details | Action Required |
|---|---|---|---|
| `pyproject.toml:29-31` | **`cryptography<49` cap** | `"cryptography>=48.0.1,<49"` blocked by `nvidia-nat-core 1.9`. | Lift cap to `"cryptography>=50.0.0"` in Wave 4. |
| `pyproject.toml:58-71` | **`[project.optional-dependencies].nat`** | `nvidia-nat[mcp]==1.9.0` + 8 CVE floor pins (`authlib`, `click`, `pyjwt`, `python-multipart`, `mcp`, `soupsieve`, `starlette`, `urllib3`). | Replace with `mcp` extra (`mcp>=1.28.1,<2`, `starlette>=1.3.1`, `uvicorn>=0.44.0`, `click>=8.3.3`, `pyjwt>=2.15.0`, `python-multipart>=0.0.27`). Drop `authlib` & `soupsieve`; move `urllib3` floor to `assurance-compass`/`dev` if needed. |
| `pyproject.toml:88-90, 91-111` | **`all-backends` & `all` extras** | `all-backends = ["nomos[nat,openai,anthropic]"]`; `all` pulls `all-backends`. | Point `all-backends` to `nomos[mcp,openai,anthropic]`; add `mcp` to `dev` / `grpc` floors. |
| `pyproject.toml:118-119` | **Entry point** | `[project.entry-points.'nat.plugins'] nomos = "nomos.nat.plugin"`. | Delete in Wave 4; optionally add `[project.scripts]` (`nomos-council` / `nomos-mcp-serve`). |
| `uv.lock` & `deploy/assurance/requirements.lock:1-2, 52` | **Locked NAT & `cryptography==48.0.1`** | Locks `nvidia-nat*` 1.9.0 + 22 exclusive transitive deps; pins `cryptography==48.0.1` in assurance image. | Regenerate `uv.lock` (`uv lock`) and `deploy/assurance/requirements.lock` (`uv export`) in Wave 4. |
| `.github/workflows/ci.yml:81-86` | **CI job** | `Validate published NAT extra` runs `pip install ".[nat]"` + `pip check`. | Update to `Validate published MCP extra` (`pip install ".[mcp]"` + `pip check` + import check for `nomos.mcp_server`). |
| `deploy/Dockerfile:41-42, 54-57, 67, 97, 99` | **Docker build, smoke check, healthcheck, entrypoint** | Uses `--extra nat`, verifies `from nat.builder.builder import Builder` (`L67`), probes `/debug/tools/list` (`L97`), runs `ENTRYPOINT ["nat", "mcp", "serve", "--config_file", "configs/council_nat_workflow.yaml", "--host", "0.0.0.0"]` (`L99`). | Switch `ENTRYPOINT` in Wave 3 (`python -m nomos.mcp_server --host 0.0.0.0`); switch `--extra nat` -> `--extra mcp` and smoke check in Wave 4. Keep `/debug/tools/list`. |
| `deploy/executor-constraints.txt:4-6, 12` | **Comment** | Documents executor is separate from `uv.lock` because executor skips NAT (`cryptography==50.0.0`). | Update comment in Wave 4 once `uv.lock` aligns on `cryptography>=50`. |
| `LICENSE-THIRD-PARTY:117-120` | **Third-party notices** | Lists `nvidia-nat* 1.9.0` and its 22+ exclusive transitive deps. | Regenerate third-party license inventory in Wave 4. |
| `integrations/nemo-relay/` (`pyproject.toml`, `uv.lock`) | **Checked — zero dependency** | Depends only on `mcp>=1.9,<2` and `cryptography>=42` (`50.0.2` locked). | No package changes needed; only update doc/test comments referencing `nomos/nat/functions.py`. |

### 2.3 Configs, Deployment, Monitors, Executors & Scripts

| File & Lines | Coupling Type | Details | Action Required |
|---|---|---|---|
| `configs/council_nat_workflow.yaml:1-134` | **NAT workflow YAML** | Sets `runner_class: nomos.nat.stateless_worker.StatelessMCPWorker`, wires `COUNCIL_CATALOG_PATH` across 18 tools, sets `enable_debate: false`, `max_debate_rounds: 1`, and `workflow._type: council_propose_intent`. | Retire in Wave 4; fold `enable_debate` / `max_debate_rounds` / `max_concurrency` / `max_request_bytes` into `MCPServerConfig` + CLI/env defaults (`COUNCIL_CATALOG_PATH`). |
| `configs/council.yaml:10, 13-14, 491-497` & `deploy/kubernetes/nomos/files/council/council.yaml:10, 13-14, 491-497` | **CLI docs & `nat:` section** | Header comments show `python -m nomos.nat.run` and `nat mcp serve`; `L493-497` declares `nat:` (`host`, `port`, `transport`, `server_name`). | Update header comments; support `server:`/`mcp:` with `nat:` alias. |
| `configs/local_council_catalog.yaml:14-18` & `deploy/kubernetes/nomos/files/council/local_council_catalog.yaml:14-18` | **Catalog `nat:` defaults** | Declares `nat:` listener defaults (`host: "127.0.0.1"`, `port: 9901`, `transport: "streamable-http"`). | Keep `nat:` alias-compatible; migrate to `server:`/`mcp:` in docs/defaults. |
| `deploy/docker-compose.yml:161, 177-179, 196, 219` | **Env & health probe** | `COUNCIL_WORKFLOW_MAX_CONCURRENCY`, `COUNCIL_CATALOG_PATH`, `http://localhost:9901/debug/tools/list`, `MONITOR_UPSTREAM_HEALTH`. | Zero breaking change if native server preserves env vars and `GET /debug/tools/list`. |
| `deploy/docker-compose.mtls.yml:72, 117` | **mTLS entrypoint override** | Overrides `entrypoint: ["nat", "mcp", "serve", "--config_file", "configs/council_nat_workflow.yaml", "--host", "127.0.0.1"]`; `MONITOR_UPSTREAM_HEALTH=https://council:9443/debug/tools/list`. | Update `entrypoint` to `["python", "-m", "nomos.mcp_server", "--host", "127.0.0.1"]` in Wave 3. |
| `deploy/kubernetes/nomos/templates/council.yaml:111-113, 201-209, 224-225, 238, 241, 250, 253` | **Helm command & probes** | `mtls.enabled` overrides `command` to `["nat", "mcp", "serve", ..., "--host", "127.0.0.1"]`; liveness/readiness probes hit `/debug/tools/list`. | Update `command` at `L112` to `["python", "-m", "nomos.mcp_server", "--host", "127.0.0.1"]` in Wave 3; keep `/debug/tools/list` probes. |
| `deploy/kubernetes/nomos/templates/monitor.yaml:65` & `deploy/scripts/compose-verify.sh:89` & `deploy/kubernetes/scripts/kind-verify.sh:49` | **Health checks** | Probe `/debug/tools/list` and assert `b"council_"` in response. | Preserved untouched by keeping `GET /debug/tools/list` on native server. |
| `deploy/nginx/council-mtls.conf:12, 34` & `deploy/kubernetes/nomos/templates/council-mtls-config.yaml:40, 54` | **mTLS nginx sidecar** | Sets `client_max_body_size 0` and `proxy_set_header Host 127.0.0.1:9901`. | Compatible with native server's loopback `TransportSecuritySettings`. (Consider tightening `client_max_body_size` in follow-up; enforce `BodySizeLimitMiddleware` in ASGI regardless.) |
| `monitor/server/main.py:55, 61-68, 333-349, 476-487` & `monitor/server/proxy.py` | **Monitor `/mcp` proxy & health** | Expects SSE (`json_response=False`) on `/mcp` and `GET /debug/tools/list`. | Preserved untouched. |
| `monitor/server/ledger_api.py:8, 43-48` | **`service` mode `/debug/tools/call` gap** | Calls `POST {api_url}/debug/tools/call/council_ledger_page` — works against `assurance/council_source.py` bridge, **fails in `service` mode** (`docker-compose.service.yml:108`, `kind-values.yaml:77`) where `MONITOR_LEDGER_API_URL` points straight to `council:9901`. | Update `ledger_api.py` in Wave 2 to call stateless `/mcp` JSON-RPC when targeting Council, while retaining `/debug/tools/call/{tool}` compatibility for `assurance` bridges (`test_monitor_bridge_auth.py:19`). |
| `monitor/server/redis_stats.py:7` | **Comment** | References `nomos/nat/telemetry_sink.py`. | Update comment to `nomos/service/telemetry.py`. |
| `executors/docker/main.py:196, 221-242` | **Startup key fetch** | Primary `POST /mcp` (`council_get_public_key`); fallback `POST /debug/tools/call/council_get_public_key` (`test_executor_main_startup.py:145`). | Primary `/mcp` works identically; retain fallback or leave graceful fallback untouched. |
| `assurance/council_source.py:5, 161-162, 186, 224-230` | **Strict stateless MCP client** | **Fails closed if `mcp-session-id` header is returned**; requires `protocolVersion == "2025-03-26"`, `isError=False`, JSON in `content[0].text`. | Preserved 100% by `StreamableHTTPSessionManager(stateless=True, json_response=False)`. |
| `nomos/grpc/mcp_client.py` & `demo/server/council.py` | **MCP Streamable-HTTP clients** | Open fresh `streamablehttp_client` session per tool call; parse `content[0].text` JSON dict. | Preserved 100%. |
| `scripts/agent_accounts.py:656`, `scripts/system_one_filter_probe.py:21`, `scripts/run_test_suite.py:114, 136, 138, 154, 162, 246` | **Scripts & test runner** | Comments, `COUNCIL_CATALOG_PATH` check, and `run_test_suite.py` file names/matrix labels (`test_nat_functions.py`, `test_nat_run.py`, `test_stateless_worker.py`). | Update comments and `run_test_suite.py` suite mappings when tests rename/move. |

### 2.4 Tests & Fixtures

1. **Category A — Direct `nat.*` Internals Tests (7 files — rewrite onto `nomos.mcp_server`):**
   - [`tests/fixtures/delivery_exact_fixture.py`](../../tests/fixtures/delivery_exact_fixture.py) (`L18-24, 32-199`): Uses `WorkflowBuilder`, `MCPFrontEndConfig`, `StatelessMCPWorker`, `nvidia-nat-*` metadata versions -> rebuild on `nomos.mcp_server.app` + `DeliveryASGI`.
   - [`tests/test_stateless_worker.py`](../../tests/test_stateless_worker.py) (`L13-113`): Skips when `nat` absent; monkeypatches `MCPFrontEndPluginWorker` -> replace with `tests/test_mcp_server.py` testing `stateless=True`, `json_response=False`, and `DeliverySink` cleanup on startup failure.
   - [`tests/test_workflow_concurrency.py`](../../tests/test_workflow_concurrency.py) (`L9, 27-42, 45-327, 330-404`): Tests `_SizedSessionManager`, `RedactCredentials` on `nat.*` loggers, and `WorkflowBuilder` + `StatelessMCPWorker` -> migrate `RedactCredentials` tests to `mcp.*`/`starlette.*`/`uvicorn.*`/`nomos.*` loggers and test `COUNCIL_WORKFLOW_MAX_CONCURRENCY` + leaked-secret redaction over real ASGI `nomos.mcp_server`.
   - [`tests/test_tool_call_authorization.py`](../../tests/test_tool_call_authorization.py) (`L24-41, 150-233`): Uses `nat.plugins.mcp.server.tool_converter.create_function_wrapper` -> replace `_authorize_through_mcp` with real `nomos.mcp_server` `ClientSession.call_tool("council_authorize", ...)` over `httpx.ASGITransport`.
   - [`tests/test_registry_lifecycle.py`](../../tests/test_registry_lifecycle.py) (`L16, 19-21, 115-201, 251-344`): **Cross-file trap!** `L16` calls `pytest.importorskip("nat")`, yet `tests/test_registry_single_check.py:11-12` and `tests/test_registry_mounted_config_update.py:24` import `FakeService`, `_change`, `_request`, and `registry` from it -> remove `importorskip("nat")`, move tool-factory checks to `nomos.mcp_server.tools`.
   - [`tests/test_dynamic_councils.py`](../../tests/test_dynamic_councils.py) (`L110-174, 234-249`): Calls `plugin.council_list_councils`/`council_create_council` and `_management_token_error` -> migrate to `nomos.mcp_server.tools` / `nomos.service.management`.
   - [`tests/test_shield_and_drain.py`](../../tests/test_shield_and_drain.py) (`L80-97`): `pytest.importorskip("nat")` just to import `_read_in_thread` from `nomos.nat.plugin` -> move `_read_in_thread` to `nomos/service/` and drop `importorskip`.

2. **Category B — `nomos.nat.*` Imports / `CouncilSettings.nat` Schema (~34 files — update imports/targets):**
   - Python imports, `monkeypatch.setattr("nomos.nat...")`, and `caplog` logger names: `test_nat_functions.py`, `test_nat_run.py`, `test_opa_nat_integration.py`, `test_registry_mounted_config_update.py` (`L18` also has unnecessary `importorskip("nat")`), `test_registry_single_check.py`, `test_council_registry.py`, `test_multi_council_api.py`, `test_delivery_trace.py`, `test_cancellation_waits.py`, `test_workflow_runtime.py`, `test_workflow_store_postgres.py`, `test_decision_deadlines.py`, `test_service_resource_lifecycle.py`, `test_telemetry_sink.py`, `test_telemetry_sign_isolation.py`, `test_one_to_one_ledger.py`, `test_opa_close_lifecycle.py`, `test_duplicate_json_arguments.py`, `test_audit_duplicate_failclosed.py`, `test_denial_guidance.py`, `test_e2e_writ_lifecycle.py`, `test_parallel_council_review.py`, `test_pooled_clients_mtls.py`, `test_pre_intent_dependency_availability.py`, `test_monitor_token_usage.py`, `test_approved_fallback_contract.py`, `test_approved_fallback_contract_sdk_service.py`, `test_llm_fallback.py`, `test_llm_fallback_service.py`, `test_system_one_member_zero.py`.
   - Config `nat:` schema assertions: `test_config.py` (`L298-301, 476-488, 594-958`), `test_approved_fallback_contract_config.py` (`L144, 162`), `test_system_one_filter_validate_script.py` (`L122`), `test_system_one_member_zero.py` (`L416`).

3. **Category C — Black-Box MCP / E2E / Compose / Kind Golden Oracles (keep unmodified as parity checks):**
   - `tests/test_mcp_live_integration.py`, `tests/test_multi_council_mcp_live.py` (asserts exact 16-tool list in `EXPECTED_TOOLS`), `tests/test_grpc_live_smoke.py`, `tests/test_grpc_mcp_client.py`, `tests/test_deploy_compose_security.py` (update `--extra` check in `L396-412` & comment `L372` when `nat` extra is replaced by `mcp`), `tests/test_mtls_deployment.py` (`L346, 354, 358, 1129`), `tests/test_monitor_api.py` (`L247, 317`), `tests/assurance/test_council_source.py` (`L151`), `tests/assurance/test_monitor_bridge_auth.py` (`L19`), `tests/test_executor_main_startup.py` (`L145`).

### 2.5 Documentation, Diagrams & Agent Rules

- **Agent rules:** `.agents/architecture.md:40, 46` (remove `NAT` from Level 0 exclusions; list `nomos/service` and `nomos/mcp_server`).
- **Docs & README:** `README.md:227`, `docs/development.md:76, 161, 182`, `docs/deployment-setup.md:136, 520, 761-764`, `docs/council-mcp-validation.md:356`, `docs/delivery-tracing.md:31`, `docs/reference/mcp-api.md:16`, `docs/proposals/13_council_stats_via_redis.md:47, 84`.
- **HTML guides & interactive pages:** `docs/guides/01-council-cluster-deployment.html:439-440`, `docs/guides/03-agent-integration.html:596`, `docs/interactive/deployment.html:129`, `docs/interactive/workflow.html:1227`, `docs/interactive/certified-evidence-verification.html:836, 851, 856, 915, 959`.
- **Diagrams:** `docs/assets/diagrams/build_diagrams.py:144, 646`, `docs/proposals/diagrams/container_topology.dot:41` (+ regenerate `container_topology.png`). *(Generated SVGs under `docs/assets/diagrams/*.svg` have zero NAT references.)*
- **Integration docs/comments:** `integrations/nemo-relay/DESIGN.md:674`, `integrations/nemo-relay/docs/architecture/09-testing.md:57`, plus comments in `integrations/nemo-relay/tests/{test_e2e_evidence,test_local_results,test_tool_definitions}.py`.

### 2.6 False Positives Explicitly Excluded

The following files matched initial keyword sweeps but have **zero NeMo Agent Toolkit dependency**:
- `scripts/test_valid_operations.py` (`L377, 1160–1250`): AWS VPC NAT Gateways (`aws_nat_gateway.prod_az1`, `nat-0a1b...`, `nat-replace-*.tfplan` in Terraform TF19/TF20).
- `tests/test_permissions.py` (`L25, 206`): Historical docstrings mentioning `"NAT-shaped intent"` / `"NAT-created intents"`.
- `tests/test_parallel_council_review.py` (`L329, 451`) & `tests/assurance/test_analysis.py` (`L303`): Substring matches on `"native_denial"` and `"native_execution"` (though `test_parallel_council_review.py:29` imports `nomos.nat.functions`).
- `integrations/nemo-relay/tests/test_tool_definitions.py` (`L516-519`): `"provider_native"`.

---

## 3. Target Architecture (D1–D8 & Lakos Levelized Design)

### 3.1 Physical Package & Acyclic Dependency DAG (D1, D5)

Splitting `nomos/nat/` into `nomos/service/` (Levels 5–7) and `nomos/mcp_server/` (Levels 8–12) eliminates the upward dependency where `nomos/nat/functions.py:3400` currently imports `delivery_trace.py` (which pulls in `mcp.server.lowlevel.server`) and preserves strict Lakos levelization (`level(X) = 1 + max(level(dep))`).

```mermaid
flowchart TD
    subgraph L04["Levels 0–4: Existing Core Foundations"]
        CORE["nomos.level_0..4, strict_json, config, store, auth, opa, llm, system_one, nomos_runtime"]
    end

    subgraph L5["Level 5: Service Contracts & Pure Helpers"]
        SCH["nomos.service.schemas"]
        ERR["nomos.service.errors"]
        AUD["nomos.service.audit"]
        WFR["nomos.service.workflow_runtime"]
        TEL["nomos.service.telemetry"]
        EVD["nomos.service.evidence"]
    end

    subgraph L6["Level 6: Orchestrator & Management"]
        MGT["nomos.service.management"]
        SVC["nomos.service.council_service"]
    end

    subgraph L7["Level 7: Registry & Standalone CLI"]
        REG["nomos.service.registry"]
        CLI["nomos.service.cli"]
    end

    subgraph L8["Level 8: MCP Security & Tracing"]
        SEC["nomos.mcp_server.security"]
        TRC["nomos.mcp_server.delivery_trace"]
    end

    subgraph L9["Level 9: MCP Tool Dispatch"]
        TLS["nomos.mcp_server.tools"]
    end

    subgraph L10["Level 10: Compatibility Routes"]
        DBG["nomos.mcp_server.debug_routes"]
    end

    subgraph L11["Level 11: ASGI App Factory"]
        APP["nomos.mcp_server.app"]
    end

    subgraph L12["Level 12: Uvicorn CLI"]
        MAIN["nomos.mcp_server.main"]
    end

    CORE --> L5
    SCH & CORE --> MGT
    SCH & ERR & AUD & WFR & TEL & EVD --> SVC
    SVC & SCH --> REG
    SVC & SCH --> CLI
    CORE --> SEC
    CORE --> TRC
    REG & MGT & SCH & SEC & TRC --> TLS
    TLS --> DBG
    REG & TLS & DBG & SEC & TRC --> APP
    APP & CORE --> MAIN
```

### 3.2 Module Responsibilities & Explicit Interfaces (D1–D8)

#### Package A: `nomos/service/` (Zero `mcp`, `starlette`, `uvicorn`, or `nat` imports)

| Module | Lakos Level | Responsibility & Public Interface |
|---|---|---|
| `nomos/service/schemas.py` | 5 | All 18 tool I/O Pydantic models (`ProposeIntentInput/Output`, `AuthorizeInput(DuplicateSafeJsonModel)/Output`, `IntentStatus*`, `PendingApprovals*`, `LedgerPage*`, `LedgerEntry*`, `PublicKey*`, `WritStatus*`, `Council*Input`, `CouncilManagementOutput`, `MemberVote`, `ChairmanInfo`, `DebateRound`). |
| `nomos/service/errors.py` | 5 | `DependencyUnavailableError`, `DEPENDENCY_TRANSPORT_ERRORS`. |
| `nomos/service/audit.py` | 5 | Pure `build_intent_review_ledger_payload()` (moved from `review_audit.py`). |
| `nomos/service/workflow_runtime.py` | 5 | `WorkflowRuntime(store, *, capacity, read_workers=4, write_workers=4)` and `drain(future)` shielding helper. |
| `nomos/service/telemetry.py` | 5 | `RedisTelemetrySink` + `CouncilTelemetryPublisher`. |
| `nomos/service/evidence.py` | 5 | `validate_certified_evidence_result()`, `validate_evidence_payload_matches_result()`, `render_certified_evidence()`, `verify_certified_evidence_batch()` (bounded concurrent store checks with cancel-and-drain and deterministic input-order errors). |
| `nomos/service/management.py` | 6 | `authorize_management_call()` (`hmac.compare_digest` + Postgres mode mutation denial) and `CatalogManagementService` wrapping `CouncilCatalogStore` (depends on `schemas` L5). |
| `nomos/service/council_service.py` | 6 | `CouncilService`, `build_denial_guidance()`, `_is_duplicate_review_violation()`. Injects `on_authorize_output: Callable[[AuthorizeOutput], None] | None = None` (**D4/D6**) so `CouncilService.authorize()` reports trace outcomes without importing `delivery_trace`. |
| `nomos/service/registry.py` | 7 | `CouncilRegistry`, `request_scope()`, `get_registry()`, `_catalog_fingerprint()` (stat-gated with `st_ctime_ns`, all referenced profiles tracked, consistent snapshot commit across ConfigMap `..data` swaps). |
| `nomos/service/cli.py` | 7 | Standalone interactive stdin REPL (moved from `nomos/nat/run.py`). |

#### Package B: `nomos/mcp_server/` (MCP Streamable-HTTP & Starlette/Uvicorn Adapter)

| Module | Lakos Level | Responsibility & Public Interface |
|---|---|---|
| `nomos/mcp_server/security.py` | 8 | `RedactCredentials` filter + `_redact_structure` / `_redact_text` + `redact_validation_error()`, `install_credential_redaction()` (attaching to `mcp.*`, `starlette.*`, `uvicorn.*`, `nomos.*`), `workflow_max_concurrency()`, `build_transport_security_settings()`, `BodySizeLimitMiddleware` (HTTP 413), and `StrictJsonRpcMiddleware` (`strict_json_loads` on `POST /mcp`). |
| `nomos/mcp_server/delivery_trace.py` | 8 | `DeliverySink`, `DeliveryASGI`, `current_trace()`, `observe_authorize_output()`, `install_handler_observers(server)`. Updates `source_hash` paths (`delivery_trace.py`, `app.py`, `tools.py`, `../service/council_service.py`) so startup never raises `FileNotFoundError`. |
| `nomos/mcp_server/tools.py` | 9 | Declarative `ToolSpec` table for all 18 `council_*` tools (`name`, `description`, `input_model`, `handler`, `require_explicit`, `uses_runtime`), `@server.list_tools()`, `@server.call_tool(validate_input=False)` dispatcher, per-tool `asyncio.Semaphore` concurrency gate, `request_scope()` lease, and `_read_in_thread()` offload for ledger reads. |
| `nomos/mcp_server/debug_routes.py` | 10 | Explicit read-only routes: `GET /healthz` and `GET /debug/tools/list` (`{"tools": [{"name": ..., "description": ...}]}`). Depends on `tools` L9. **No** generic `/debug/tools/call/{tool}` route. |
| `nomos/mcp_server/app.py` | 11 | `create_mcp_server()` (`mcp.server.lowlevel.Server`) + `create_asgi_app()` (`Starlette` + `StreamableHTTPSessionManager(stateless=True, json_response=False, security_settings=...)` + `Route("/mcp", ...)` ASGI wrapper + `lifespan` + `BodySizeLimitMiddleware` + `StrictJsonRpcMiddleware` + `DeliveryASGI`). |
| `nomos/mcp_server/main.py` / `__main__.py` | 12 | CLI entrypoint (`python -m nomos.mcp_server` / `nomos-mcp-serve`) parsing `--host`, `--port`, `--config`, `--enable-debate`, `--max-debate-rounds`, `--max-concurrency`, `--max-request-bytes`, enforcing `nomos_runtime.tls` when TLS is enabled, and running `uvicorn.Server(uvicorn.Config(..., server_header=False))`. |

### 3.3 Core Server Design Details (`lowlevel.Server` + `StreamableHTTPSessionManager`)

1. **Tool Registration & Schema/Error Parity (`tools.py`):**
   - `@server.list_tools()` returns `types.Tool(name=spec.name, description=spec.description, inputSchema=_public_input_schema(spec.input_model), outputSchema=_WRAPPED_RESULT_OUTPUT_SCHEMA)` (advertising `{"result": <string>}` `outputSchema` across all 18 tools and keeping the three authorize aliases' public `inputSchema` to the exact legacy top-level keys `{"$defs", "properties", "required", "title", "type"}` with no top-level `"oneOf"`, matching the pinned NAT 1.9.0 TCP wire baseline). Domain validation (`DuplicateSafeJsonModel`, `infer_structured_api_version`, `validate_operation_shape`) still runs server-side via `AuthorizeInput.model_validate`.
   - `@server.call_tool(validate_input=False)` **must** disable `lowlevel.Server`'s built-in `jsonschema.validate` pass because:
     1. Server-side `AuthorizeInput.model_validate` (`infer_structured_api_version` + `validate_operation_shape`) is the authoritative validator for command-vs-`tool_call` exclusivity and omitted-`api_version` -> `"v2"` promotion.
     2. `executors/docker/main.py:175` passes `{"query": ""}` to `council_get_public_key`.
     3. `lowlevel.Server`'s built-in `jsonschema` error handler echoes raw `e.message` (which may embed `auth_token`, `management_token`, or `env`).
   - Instead, `call_tool` validates `spec.input_model.model_validate(arguments or {})` inside a `try/except ValidationError` block, sanitizes any `ValidationError` string via `redact_validation_error()` before logging or raising/returning `CallToolResult(isError=True)`, and preserves exact per-tool exception vs. JSON-error semantics:
     - `council_v2_propose_intent`, `council_v2_authorize`, `council_pending_approvals`, `council_get_public_key`, `council_ledger_page`, `council_ledger_get`, and the 6 management tools catch `ValueError`/`CouncilCatalogStoreError` and return `isError=False` with serialized JSON (`status="error"` / `success=false`).
     - `council_propose_intent`, `council_v1_propose_intent`, `council_authorize`, `council_v1_authorize`, `council_check_status`, `council_check_writ_status` let `ValueError` from `registry.get()`/`service_for_*()` surface as MCP `isError=True` (matching `tests/test_workflow_concurrency.py:397`, with `structuredContent` omitted).
   - For `isError=False` tool results, return `types.CallToolResult(content=[types.TextContent(type="text", text=output_json)], structuredContent={"result": output_json}, isError=False)` matching NAT 1.9.0 (`arc-pinned-wire-baseline`). Also update `monitor/server/proxy.py` (`_extract_tool_payload_from_json`) to unwrap `{"result": "<json>"}` in addition to direct structured dicts and `content[*].text`.

2. **Concurrency Cap & Starlette `lifespan` Drain Ordering (`app.py`, `tools.py`):**
   - Acquire the per-tool `asyncio.Semaphore(limit)` (from `COUNCIL_WORKFLOW_MAX_CONCURRENCY`, default `8`, `0` = uncapped) **before** entering `registry.request_scope()` so queued requests do not pin retired `CouncilService` generations during catalog hot-reload.
   - Nesting order from outer to inner:
     1. **`DeliveryASGI`** (outermost ASGI middleware) -> `sink.close()` executes in `finally` after Starlette lifespan finishes, capturing `http_final` / `mcp_handler_failed` events during shutdown.
     2. **Lifespan outer (`registry.retain_owner()` -> `await registry.release_owner()`)** -> owns `CouncilRegistry` teardown.
     3. **Lifespan inner (`async with session_manager.run(): yield`)** -> owns the `StreamableHTTPSessionManager` `anyio` task group.
   - On shutdown, Uvicorn drains active HTTP requests before exiting lifespan; if any SSE stream remains open, exiting `session_manager.run()` first cancels the task group and waits for shielded critical sections (`drain` / `_shield_and_drain`) to finish and release `request_scope()` leases before `registry.aclose()` closes shared pools (`WorkflowRuntime`, `WritSigningExecutor`, `CouncilTelemetryPublisher`, `OPAHttpClient`, `SystemOneClient`, `_ledger_executor`, `RedisStore`).

3. **`Route("/mcp", ...)` ASGI Wrapper (`app.py`):**
   - Mount `Route("/mcp", endpoint=StreamableHTTPASGIApp(session_manager), methods=["POST", "GET", "DELETE"])` (rather than `Mount("/mcp", ...)` which issues `307` redirects to `/mcp/`).

### 3.4 Config Migration & `council_nat_workflow.yaml` Retirement

1. **Rename `NATConfig` -> `MCPServerConfig` (`nomos/config/settings.py`):**
   - Add `MCPServerConfig` (`host`, `port`, `transport`, `server_name`, `enable_debate: bool = False`, `max_debate_rounds: int = 1`, `max_concurrency: int | None = None`, `max_request_bytes: int = 16 * 1024 * 1024`, `allowed_hosts`, `allowed_origins`).
   - Accept `server:` (or `mcp:`) on `CouncilSettings` and catalog entries while retaining `nat:` as a Pydantic `AliasChoices` / validator alias so existing `council.yaml` files and `tests/test_config.py` (`BindCheck("nat.host", ...)`) remain backward-compatible.
2. **Retire `configs/council_nat_workflow.yaml` in Wave 4:**
   - All of its settings move natively: `runner_class` -> built into `nomos.mcp_server`, `COUNCIL_CATALOG_PATH` -> read directly by `nomos.mcp_server.main` (default `configs/local_council_catalog.yaml`), `enable_debate=false` / `max_debate_rounds=1` -> `MCPServerConfig` / CLI flags (`--enable-debate`, `--max-debate-rounds`), and the 18 tool bindings -> `nomos/mcp_server/tools.py`.

### 3.5 Wire-Compatibility Matrix

| Contract / Consumer Surface | NAT Behavior Today | Native `nomos/mcp_server` Behavior | Status |
|---|---|---|---|
| `POST /mcp` (`MCP-Protocol-Version`: `2025-03-26`, `2025-06-18`) | SSE (`text/event-stream`, `json_response=False`), no `mcp-session-id` (`stateless_http=True`) | Identical via `StreamableHTTPSessionManager(stateless=True, json_response=False)` | **100% Parity** |
| Tool list & schemas (`18` tools) | `tools/list` returns 18 tools with flat top-level `AuthorizeInput` schema (`$defs, properties, required, title, type`, no top-level `oneOf`) and `outputSchema` (`{"result": <string>}`) | Identical via `_public_input_schema(spec.input_model)` + `_WRAPPED_RESULT_OUTPUT_SCHEMA` + `ToolSpec` table | **100% Parity** |
| Tool result payload | `content=[TextContent(type="text", text="<json>")]` + `structuredContent={"result": "<json>"}` on `isError=False`; no `structuredContent` on `isError=True` | Identical via `lowlevel.Server` `CallToolResult` | **100% Parity** |
| `assurance/council_source.py` | Rejects any response with `mcp-session-id`; asserts `2025-03-26` | `stateless=True` emits no `mcp-session-id` | **100% Parity** |
| `monitor/server/proxy.py` | Streams SSE frames on `/mcp`, probes `GET /debug/tools/list` | Preserved via `json_response=False` + `debug_routes.py`; `_extract_tool_payload_from_json` handles direct dict, `{"result": "<json>"}`, and `content[*].text` | **100% Parity + Fixed** |
| `POST /debug/tools/call/{tool}` | NAT 1.9.0 already returns `404` on `/debug/tools/call/council_list_councils` / mutating tools (`monitor/server/ledger_api.py` calling it against Council in `service` mode was a pre-existing client/Council mismatch) | Wave 2 updates `ledger_api.py` to speak `/mcp` JSON-RPC for Council while keeping `/debug/tools/call/*` for `assurance-reader` bridges | **Fixed Gap** |
| `GET /debug/tools/list` | Returns `{count, server_name, tools:[name, description, is_workflow]}` (`is_workflow: true` across all 18 NAT-registered tools); `?name=<tool>` adds schema; `?name=missing` returns `404` | Identical `{count, server_name, tools}` structure with `is_workflow: true` across all 18 tools (plus lazy cached static metadata); minor intentional delta: `?name=missing` returns JSON `404` (`{"detail": ...}`) rather than plain text | **Parity + Intentional JSON 404** |
| `initialize` capabilities & `isError=True` text | Advertises empty `prompts`/`resources` capabilities alongside `tools`; `check_status` wraps domain errors with NAT prefix | Intentional delta: advertises `tools` capability only (no unused empty `prompts`/`resources`); `isError=True` returns concise redacted error text cleanly | **Intentional Cleanup** |
| `GET /debug/memory/stats` | Exposed by NAT debug frontend | Intentionally retired (not used by any consumer, probe, or test) | **Retired** |
| `executors/docker/main.py` | Primary `POST /mcp` (`council_get_public_key`), fallback `/debug/tools/call/...` | Primary `/mcp` succeeds directly | **100% Parity** |
| `nomos/grpc/mcp_client.py` & `demo/server/council.py` | Fresh `streamablehttp_client` per call, parses `content[0].text` | Pooled persistent `httpx.AsyncClient` HTTP/1.1 keep-alive (eliminating per-call TCP/mTLS handshakes) | **100% Parity + Faster** |

### 3.6 Parallelism & Performance Upgrades (Items #1–#6)

Folding six targeted concurrency/latency upgrades directly into `nomos/service/` and `nomos/mcp_server/` eliminates structural bottlenecks exposed during the NAT audit, paired with a matched baseline-vs-candidate benchmark protocol:

1. **Stat-Gated Consistent-Snapshot Steady State in `CouncilRegistry` (`nomos/service/registry.py`):**
   - *Problem:* `reload_if_changed()` currently acquires `self._reload_lock` and runs synchronous `read_bytes()` + `yaml.safe_load()` + SHA-256 over the catalog and every referenced profile on **every** `get()`, `service_for_propose()`, and `service_for_authorize()`.
   - *Design:* Cache a lightweight stat signature `_stat_signature(path, ref_paths)` capturing `(realpath, st_dev, st_ino, st_mtime_ns, st_ctime_ns, st_size)` for the catalog file **and every referenced profile** via the unresolved `os.path.abspath` (including `st_ctime_ns` so same-size writes with preserved `mtime` are still detected, while preserving immediate ConfigMap `..data` symlink rotation detection). On steady-state requests where the stat signature matches, return `False` immediately without acquiring `_reload_lock` or parsing YAML. Only when stat/realpath metadata changes: acquire `_reload_lock`, re-check stat, read and parse a complete candidate snapshot (`_catalog_fingerprint` + `load_council_catalog` offloaded via `asyncio.to_thread()`), and commit `_catalog`, `_fingerprint`, `_stat_signature`, and `_generation` atomically — leaving the prior known-good state intact on mid-swap YAML/IO failure and returning `False` (without retiring services) on identical remounts.
2. **Eliminate NAT `SessionManager` Overhead; Preserve Default `max_concurrency=8` with `0` Opt-In (`nomos/mcp_server/security.py`, `tools.py`):**
   - *Problem:* NAT layers `tool_converter` → `SessionManager` → `Runner` → `Function.ainvoke` + double Pydantic validation on every call.
   - *Design:* Removing NAT eliminates the runner/converter hop directly. Keep `workflow_max_concurrency()` default at `8` (matching NAT's `_NAT_DEFAULT_MAX_CONCURRENCY = 8`) until matched baseline-vs-candidate load tests validate queue bounds for switching the default, while preserving `COUNCIL_WORKFLOW_MAX_CONCURRENCY=0` opt-in to delegate concurrency solely to `LimiterPool`, `OPAHttpClient` admission, `WorkflowRuntime`, `WritSigningExecutor`, and EWMA `_overload_rejection`. When positive `N` is active, acquire per-tool `asyncio.Semaphore(N)` *before* `registry.request_scope()`.
3. **`uvicorn[standard]` (`uvloop` + `httptools`) (`pyproject.toml`, `nomos/mcp_server/main.py`):**
   - Pin `uvicorn[standard]>=0.44.0` in `[project.optional-dependencies].mcp` (`uvloop` and `httptools` are already in `uv.lock`, ~1.2 MiB total, leaving 49 packages / 34.33 MiB compressed wheels vs 87 / 74.41 MiB with NAT).
4. **Pooled `httpx.AsyncClient` in Internal MCP Clients (`nomos/grpc/mcp_client.py`, `demo/server/council.py`, `monitor/server/ledger_api.py`):**
   - Reuse a long-lived `httpx.AsyncClient` (keep-alive pool, with explicit `aclose()`) across tool calls instead of opening a fresh TCP + mTLS connection per call.
5. **Concurrent Read Pool & Per-`intent_id` Write Lanes in `WorkflowRuntime` (`nomos/service/workflow_runtime.py`):**
   - *Problem:* `WorkflowRuntime` hardcodes `_read_executor(max_workers=1)` + `Semaphore(1)` (serializing all status/pending reads) and a single serial `_write_loop` on `_write_executor(max_workers=1)` (head-of-line blocking unrelated `intent_id`s).
   - *Design:* Parameterize `read_workers: int = 4` and `write_workers: int = 4` (`>= 1`). Widen `_read_executor` and `_read_gate = Semaphore(read_workers)` (draining all permits on `aclose()`). Replace the single serial `_write_loop` with per-`intent_id` serialized lanes dispatched onto `_write_executor(max_workers=write_workers)` gated by `Semaphore(write_workers)` — preserving strict monotonic version ordering and coalescing per `intent_id` while flushing unrelated `intent_id`s concurrently.
6. **Bounded Concurrent Certified-Evidence Store Checks (`nomos/service/evidence.py`):**
   - Run `_validate_certified_evidence_result` across `input_data.certified_evidence` under a bounded `asyncio.Semaphore` with explicit cancel-and-drain of all sibling tasks on exception or request cancellation (so no sibling task outlives `_RequestScope` or touches closed stores). Retain deterministic accepted prefix and **first input-order error**. Note: Ed25519/SHA-256 verification stays synchronous on the event loop; speedup comes from overlapping async store lookups (`executor_key` / `writ` checks), not crypto parallelism.

**Matched Benchmark Protocol:** Before declaring performance gains, capture a baseline on `upstream/develop` (`d5033be4`) and run interleaved matched base vs. candidate runs on the same host with a fixed workload at `1` and `>8` (`16`) concurrent clients across repeated runs, recording `p50`/`p95` latency, successful throughput, error/timeout counts, and resource usage, isolating backend overlap (Perf #1/#5/#6) from transport/client changes (Perf #2/#3/#4).

*(Non-targets kept serialized by design: `_ledger_executor(max_workers=1)` for linear hash-chain integrity, single-worker `uvicorn` per pod so `LimiterPool`/EWMA/PVC nonces remain coherent, and fail-closed auth before downstream gates.)*

---

## 4. Security & Supply-Chain Impact Analysis

### 4.1 Security Controls Preserved or Strengthened

1. **Credential Log & Error Redaction (`RedactCredentials`):**
   - **Today:** `install_credential_redaction()` only hooks `nat.builder.function` and `nat.runtime.runner`.
   - **Target:** Attach `RedactCredentials` (keeping its bounded-regex ReDoS protection, `_ENVIRONMENT_NAMES` masking, fail-closed `[log record withheld: redaction failed]`, and `exc_info`/`exc_text` stripping) to `mcp.server.lowlevel.server` (which logs raw JSON-RPC requests at `DEBUG`, including `auth_token` and `env`), `mcp.server.streamable_http`, `mcp.server.streamable_http_manager`, `starlette`, `uvicorn.error`, `uvicorn.access`, and `nomos.*`. Also sanitize Pydantic `ValidationError` messages (`input_value=...`) before returning `CallToolResult(isError=True)`.
2. **Duplicate JSON Member Rejection (`StrictJsonRpcMiddleware`):**
   - **Today:** NAT parsed JSON-RPC payloads with `json.loads()` before `AuthorizeInput(DuplicateSafeJsonModel)` ran, silently collapsing duplicate keys.
   - **Target:** `StrictJsonRpcMiddleware` on `POST /mcp` runs `strict_json_loads(body)` (`nomos/strict_json.py`) on raw HTTP body bytes before `StreamableHTTPServerTransport` parses JSON, returning HTTP `400` JSON-RPC parse error (`"Parse error: duplicate JSON object member"`) without echoing key names.
   - **Replay invariant:** The middleware's `replay_receive` must yield `{"type": "http.request", "body": body, "more_body": False}` **once** and delegate subsequent `await receive()` calls to the underlying ASGI `receive` channel so `EventSourceResponse` and `DeliveryASGI.observed_receive` still receive `http.disconnect` on client abort. Never buffer `GET` or `DELETE` requests.
3. **Request Body & Slowloris DoS Bounds (`BodySizeLimitMiddleware`):**
   - **Today:** `deploy/nginx/council-mtls.conf:12` sets `client_max_body_size 0` (note `PackagedFile.content_base64` has no schema byte maximum), leaving body buffering unbounded if reached directly.
   - **Target:** `BodySizeLimitMiddleware` enforces `COUNCIL_MAX_REQUEST_BYTES` (default `16 MiB` -> HTTP `413`, document operator tuning) on `Content-Length` and streaming chunk totals AND wraps the body-receive loop with `COUNCIL_BODY_READ_TIMEOUT_SECONDS` (default `30.0s` -> HTTP `408`) via `anyio.fail_after`, paired with Uvicorn `limit_concurrency`, `backlog`, and `timeout_keep_alive` bounds.
4. **Explicit HTTP Surface (`debug_routes.py`):**
   - **Today:** NAT 1.9.0 already returns `404` for `POST /debug/tools/call/council_list_councils`, and `monitor/server/ledger_api.py` calling `/debug/tools/call/council_ledger_page` against Council in `service` mode was a pre-existing client mismatch; NAT also exposes `GET /debug/memory/stats`.
   - **Target:** Native server exposes **only** `/mcp`, `GET /healthz`, and read-only `GET /debug/tools/list` (`{count, server_name, tools:[name, description, is_workflow]}`, plus `?name=<tool>` schema & `?name=missing` `404`), with `server_header=False` on Uvicorn. `GET /debug/memory/stats` is intentionally retired, and Wave 2 updates `monitor/server/ledger_api.py` to use `/mcp` against Council.
5. **Transport Security & `Host` Validation (`TransportSecuritySettings`):**
   - **Today:** `deploy/nginx/council-mtls.conf:34` rewrites `Host: 127.0.0.1:9901` specifically for NAT/FastMCP's loopback DNS-rebinding middleware.
   - **Target:** Pass `TransportSecuritySettings` explicitly into `StreamableHTTPSessionManager(..., security_settings=...)`:
     - When binding loopback (`127.0.0.1`, `localhost`, `::1` — e.g., behind `council-mtls` sidecar): `enable_dns_rebinding_protection=True`, `allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"]`, `allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]` (non-browser clients without `Origin` pass; malicious browser cross-origin DNS-rebinding requests are blocked).
     - When binding `0.0.0.0` (behind `monitor`, `council-gateway`, or Kubernetes Services): `enable_dns_rebinding_protection=False` (or explicit `COUNCIL_ALLOWED_HOSTS` allowlist when configured) so valid internal Service `Host` headers (`council:9901`, `nomos-council:9901`) are not rejected with HTTP `421`.
6. **All Core Council Invariants Unchanged:** `AgentAuthenticator` fail-closed token checks, `_management_token_error` (`hmac.compare_digest` + `postgres` mode block), `OPAHttpClient` fail-closed + admission queue, Tier-1b `23505` duplicate-audit integrity verification, `WritSigningExecutor` / `WorkflowRuntime` drain shielding, and `DeliveryTrace` `0o600` isolation remain intact.

### 4.2 Supply-Chain Gains (`pyproject.toml`, `uv.lock`, Docker)

1. **`cryptography>=50.0.0` Unlock:** `nvidia-nat-core==1.9.0` is the **only** package in `uv.lock` capping `cryptography<49`. Removing NAT aligns `nomos` and `deploy/assurance/requirements.lock` (currently pinned at `48.0.1`) with `agent_signup`, `deploy/executor-constraints.txt`, and `integrations/nemo-relay` on `cryptography>=50.0.0` (resolving `CVE-2026-69247`, `CVE-2026-69249`, `GHSA-537c-gmf6-5ccf`).
2. **Council Image Dependency Footprint (`deploy/Dockerfile`, `python:3.13-slim`):**
   - Current (`core + nat + anthropic + openai + grpc + postgres`): **87 packages / 74.41 MiB** compressed wheels.
   - Native (`core + mcp + anthropic + openai + grpc + postgres` with plain `uvicorn`): **46 packages / 33.10 MiB** compressed wheels (**-41 packages / -41.31 MiB**; or 49 packages / 34.33 MiB with `uvicorn[standard]`).
   - Removes 22 exclusive NAT runtime packages (`nvidia-nat*`, `numpy`, `pandas`, `networkx`, `pymilvus`, `pip`, `authlib`, `joserfc`, `orjson`, `jsonpath-ng`, `aiorwlock`, `expandvars`, `nest-asyncio2`, `pkce`, `pkginfo`, `pytz`, `tabulate`, `tzlocal`, `aiofiles`, `cachetools`, `soupsieve`) plus NAT-driven `urllib3`, `jinja2`, `fastapi`, `rich`, `pygments` from the Council container.
3. **Retained CVE Floor Pins:** Drop `authlib>=1.6.11` and `soupsieve>=2.8.4`. Retain `mcp>=1.28.1,<2` (compatible with `assurance-compass` / `litellm==1.105.1`), `starlette>=1.3.1`, `click>=8.3.3` (needed by `uvicorn`), `pyjwt>=2.15.0` (needed by `mcp`), and `python-multipart>=0.0.27` (needed by `mcp`) inside the new `mcp` extra and `grpc`/`dev` extras.

---

## 5. Phased Migration Plan (PR-by-PR Wave Breakdown)

Every wave keeps CI green and has an isolated rollback path.

### Wave 1 — Transport-Neutral Domain Extraction (`nomos/service/` + Perf #1, #5, #6)
- **Scope:**
  - Create `nomos/service/` (`schemas.py`, `errors.py`, `audit.py`, `workflow_runtime.py`, `telemetry.py`, `evidence.py`, `management.py`, `council_service.py`, `registry.py`, `cli.py`).
  - Implement **Perf #1** (stat-gated `CouncilRegistry.reload_if_changed()` with offloaded `to_thread` YAML/hash on change), **Perf #5** (`WorkflowRuntime` `read_workers=4` + per-`intent_id` concurrent `write_workers=4` lanes), and **Perf #6** (concurrent `asyncio.gather` certified-evidence validation in `evidence.py`).
  - Inject `on_authorize_output` callback into `CouncilService` (breaking the `functions.py` -> `delivery_trace.py` cycle); move `_read_in_thread` and `_management_token_error` out of `plugin.py`.
  - Add `MCPServerConfig` (`server:`/`mcp:`) with `nat:` YAML alias in `nomos/config/settings.py`.
  - Add mechanical Lakos import-boundary test (`tests/test_architecture_levels.py`); keep thin `nomos/nat/plugin.py` and `nomos/nat/stateless_worker.py` delegating to `nomos/service/`; migrate internal callers and ~30 Category B test files to `nomos.service.*`.
- **Entry Criteria:** Plan approved (and Arc-Astra6.2 design alignment on Psionic).
- **Exit Criteria:** `nat mcp serve` works unchanged; `nomos/service/` has zero imports from `mcp`, `starlette`, `uvicorn`, or `nat`; Perf #1/#5/#6 unit tests + full unit/integration suite + `ruff` + `mypy` + `bandit` + 79% coverage pass.
- **Rollback:** Revert refactor PR; runtime behavior is unchanged.

### Wave 2 — Build `nomos/mcp_server/` Side-by-Side (`uvicorn[standard]` + Perf #2, #3, #4) & Fix `monitor/server/ledger_api.py`
- **Scope:**
  - Implement `nomos/mcp_server/` (`security.py`, `delivery_trace.py` with updated `source_hash`, `tools.py`, `debug_routes.py`, `app.py`, `main.py`).
  - Implement **Perf #2** (keep `COUNCIL_WORKFLOW_MAX_CONCURRENCY=8` default with `0` opt-in, honoring positive caps via per-tool `asyncio.Semaphore`, and run matched baseline-vs-candidate benchmarks at 1 and >8 clients before considering changing the default) and **Perf #3** (`uvicorn[standard]>=0.44.0` with `uvloop`/`httptools` and `server_header=False`).
  - Add `[project.optional-dependencies].mcp` (`mcp>=1.28.1,<2`, `starlette>=1.3.1`, `uvicorn[standard]>=0.44.0`, `click>=8.3.3`, `pyjwt>=2.15.0`, `python-multipart>=0.0.27`) while keeping `nat` intact for side-by-side parity.
  - Implement **Perf #4** (pooled `httpx.AsyncClient` with `aclose()`) across `nomos/grpc/mcp_client.py`, `demo/server/council.py`, and `monitor/server/ledger_api.py` (which also switches Council reads in `service` mode to stateless `/mcp` JSON-RPC while preserving `/debug/tools/call/*` for `assurance-reader`).
  - Write blind Rung 1 parity tests + Rung 2 real ASGI/Proxy/gRPC seam tests (`tests/qa/test_mcp_server_contract.py`, `tests/test_mcp_server.py`, updated `tests/fixtures/delivery_exact_fixture.py`), verified against `mcp==1.29.1` in CI.
- **Entry Criteria:** Wave 1 merged.
- **Exit Criteria:** Native `nomos.mcp_server` passes all 18-tool schema/error/stateless-SSE/redaction/duplicate-key/body-limit/drain parity tests and `test_multi_council_mcp_live` tool contract over ASGI; `nat mcp serve` remains the default container entrypoint.
- **Rollback:** Purely additive; `nat mcp serve` is untouched.

### Wave 3 — Runtime Cutover (Dockerfile Entrypoint, Compose, Helm, Live E2E)
- **Scope:**
  - Switch `deploy/Dockerfile:99`, `deploy/docker-compose.mtls.yml:72`, and `deploy/kubernetes/nomos/templates/council.yaml:112` from `nat mcp serve --config_file configs/council_nat_workflow.yaml --host ...` to `python -m nomos.mcp_server --host ...` (preserving `--host 127.0.0.1` in mTLS mode).
  - Run full Rung 4 Compose & Kind verification (`compose-verify.sh`, `kind-verify.sh`, `test_mcp_live_integration.py`, `test_multi_council_mcp_live.py`, `test_grpc_live_smoke.py`, `scripts/test_smoke.py`, `scripts/assurance_live_council_tests.py`, `integrations/nemo-relay/tests/`).
- **Entry Criteria:** Wave 2 merged and verified on `mcp==1.29.1`.
- **Exit Criteria:** All Compose, Kind multi-replica, mTLS, gRPC, Demo, Executor, and Assurance E2E checks pass with zero regressions.
- **Rollback:** One-line `ENTRYPOINT` / `command` revert back to `nat mcp serve` (since `nvidia-nat` is still installed in Wave 3).

### Wave 4 — Decommission `nvidia-nat`, Unlock `cryptography>=50.0.0` & Docs Cleanup
- **Scope:**
  - Remove `[project.optional-dependencies].nat` and `[project.entry-points.'nat.plugins']` from `pyproject.toml`; update `all-backends` -> `nomos[mcp,openai,anthropic]`; unlock `"cryptography>=50.0.0"`.
  - Regenerate `uv.lock`, `deploy/assurance/requirements.lock`, and `LICENSE-THIRD-PARTY`.
  - Update `deploy/Dockerfile` (`--extra nat` -> `--extra mcp`, replace `from nat.builder.builder import Builder` smoke check) and `.github/workflows/ci.yml` (`Validate published MCP extra`).
  - Delete `nomos/nat/`, `configs/council_nat_workflow.yaml`, and NAT-only stubs (`test_stateless_worker.py` NAT mocks, `test_workflow_concurrency.py` NAT builder setup, `test_registry_lifecycle.py` `importorskip("nat")`), updating `scripts/run_test_suite.py` and `tests/test_deploy_compose_security.py`.
  - Update all docs, `.agents/architecture.md`, HTML guides, `container_topology.dot`/`.png`, `build_diagrams.py`, and `integrations/nemo-relay/` doc comments.
- **Entry Criteria:** Wave 3 soaking cleanly in Compose & Kind CI.
- **Exit Criteria:** Zero `nvidia-nat*` packages in `uv.lock`; `pip check`, all Rung 1–4 gates, `bandit`, `mypy`, `ruff`, `detect-secrets`, and >= 79% coverage pass.
- **Rollback:** Revert Wave 4 PR (re-enabling Wave 3 image with `nat` still removed from runtime path).

---

## 6. Verification Ladder (Rungs 1–4) & QA Strategy

1. **Rung 1 — Blind Spec-Driven Parity Suite (`tests/qa/` or `tests/test_mcp_server.py`):**
   - Tool catalog parity: `list_tools()` matches all 18 `council_*` tools, flat `AuthorizeInput` schema (`$defs, properties, required, title, type`, no top-level `oneOf`), `outputSchema` (`{"result": <string>}`), and `GET /debug/tools/list` contains `{count, server_name, tools}`.
   - Wire & stateless parity: `Accept: application/json, text/event-stream` returns `text/event-stream` (`stateless=True`, **no `mcp-session-id` header**), `structuredContent={"result": "<json>"}` on `isError=False` (omitted on `isError=True`), `content[0].text` valid JSON.
   - Error semantics parity: `council_v2_*`, read, and management tools return JSON error payloads (`isError=False`), whereas `council_propose_intent`/`v1` and `council_authorize`/`v1` raise `ValueError` (`isError=True`) on unknown `council_id`.
   - Security, bounds & performance parity: duplicate JSON object keys on `POST /mcp` -> HTTP `400` without key echo; oversized body -> HTTP `413`; `ValidationError` / runtime error logs & responses contain zero `CANARY` secrets (`auth_token`, `management_token`, `env`); `COUNCIL_WORKFLOW_MAX_CONCURRENCY` defaults to `8` (and honors `0` opt-in or positive `N`); `request_scope()` drains before `registry.aclose()`; stat-gated `CouncilRegistry` skips YAML parse on unchanged steady state, detects `st_ctime_ns`/ConfigMap swaps, and preserves prior snapshot on mid-swap failure; `WorkflowRuntime` runs concurrent reads and concurrent distinct-`intent_id` writes while preserving per-intent order; bounded certified-evidence verification preserves deterministic prefix + first input-order error and cancels/drains siblings cleanly.

2. **Rung 2 — Real Seams (ASGI, Proxy, gRPC, Storage):**
   - Real `streamable_http_client` + `ClientSession` over `httpx.ASGITransport` with `DeliveryASGI` + `install_handler_observers` (`tests/fixtures/delivery_exact_fixture.py`, `test_delivery_trace.py`).
   - Real `monitor/server/main.py` `/mcp` SSE proxy + `monitor/server/ledger_api.py` `/mcp` client against live ASGI council.
   - Real `CouncilGrpcProxy` (`nomos/grpc/server.py` + `nomos/grpc/mcp_client.py`) against loopback native MCP server.
   - Postgres (`NOMOS_TEST_DATABASE_URL`) and Redis suites (`test_workflow_store_postgres.py`, `test_audit_duplicate_failclosed.py`, `test_decision_deadlines.py`).

3. **Rung 3 — Mechanical Gates:**
   - `uv run ruff check . && uv run ruff format --check .`
   - `uv run mypy nomos`
   - `uv run bandit -c pyproject.toml -r nomos executors trusted_executor_contract monitor demo assurance`
   - `git ls-files -z | xargs -0 uv run detect-secrets-hook --baseline .secrets.baseline --exclude-files 'deploy/\.env\.example$' --`
   - `uv run pytest tests/ --ignore=tests/assurance --ignore=tests/test_grpc_live_smoke.py --ignore=tests/test_mcp_live_integration.py --ignore=tests/test_multi_council_mcp_live.py --cov --cov-report=xml:coverage.xml` (`fail_under = 79`)
   - `uv run pytest tests/assurance --cov=assurance --cov-fail-under=79`
   - `uv run python scripts/run_test_suite.py --profile unit` and `--profile integration`
   - `rg --hidden -n "nvidia-nat|from nat|import nat|nat\.plugins" nomos/ deploy/ configs/ pyproject.toml` -> 0 hits after Wave 4.

4. **Rung 4 — Cleanroom Container, Compose & Kind Parity:**
   - `hadolint deploy/Dockerfile`, `opa test policies`, `helm lint`, `helm template` (base + `kind-values.yaml`), `docker compose -f deploy/docker-compose.yml config`.
   - Live Compose & Kind stacks (including multi-replica stateless round-robin and `mtls.enabled=true`): run `deploy/scripts/compose-verify.sh`, `deploy/kubernetes/scripts/kind-verify.sh`, `pytest tests/test_mcp_live_integration.py`, `pytest tests/test_multi_council_mcp_live.py` (`NOMOS_MCP_LIVE_MUTATE=1`), `pytest tests/test_grpc_live_smoke.py`, `uv run python scripts/test_smoke.py`, `scripts/assurance_live_council_tests.py`, and `integrations/nemo-relay/tests/`.

---

## 7. Open Decisions for Sign-Off

1. **Target Package Naming (`nomos/service/` + `nomos/mcp_server/`):**
   - *Options:* (A) `nomos/service/` + `nomos/mcp_server/` (cleanly separates domain vs. transport per Lakos levels) vs. (B) consolidating everything under `nomos/mcp/` or `nomos/council/`.
   - *Committee Recommendation:* **Option A** (`nomos/service/` + `nomos/mcp_server/`), enforcing the Level 5–7 vs. Level 8–10 boundary so `nomos.grpc` and `nomos.service.cli` never depend on Starlette/Uvicorn.

2. **`nomos.nat` Compatibility Shim vs. Clean Removal:**
   - *Options:* (A) Clean break in Wave 4 (delete `nomos/nat/` completely after migrating all in-repo callers/tests in Wave 1/4) vs. (B) 1-release `DeprecationWarning` re-export stubs in `nomos/nat/{functions,registry,run}.py`.
   - *Committee Recommendation:* **Option A (Clean Break)** — re-export shims silently break `monkeypatch.setattr("nomos.nat.registry.CouncilService", ...)` style patching and violate Lakos physical honesty; no public external SDK contract exists for `nomos.nat.*`.

3. **`configs/council_nat_workflow.yaml` & `CouncilSettings.nat` Migration:**
   - *Options:* (A) Retire `configs/council_nat_workflow.yaml` in Wave 4 while keeping `nat:` as an accepted Pydantic alias for `server:`/`mcp:` in `CouncilSettings` for 1 release vs. (B) keep a YAML loader shim translating `council_nat_workflow.yaml` CLI `--config_file` flags indefinitely.
   - *Committee Recommendation:* **Option A** — `council_nat_workflow.yaml` only configures NAT plumbing (`runner_class`, anchor wiring, default `enable_debate=false`), whereas `council.yaml` `nat:` blocks exist in mounted operator ConfigMaps and benefit from an automatic alias.

4. **Timing of `cryptography>=50.0.0` Unlock:**
   - *Options:* (A) Wave 4 (in the same PR that removes `nvidia-nat[mcp]` from `pyproject.toml`) vs. (B) keep `cryptography>=48.0.1` unlocked immediately in Wave 4 without bumping the minimum floor to `>=50.0.0`.
   - *Committee Recommendation:* **Option A with `>=50.0.0` floor in Wave 4** — immediately closes `CVE-2026-69247`, `CVE-2026-69249`, and `GHSA-537c-gmf6-5ccf` in both `uv.lock` and `deploy/assurance/requirements.lock`, matching `agent_signup`, `executor-constraints.txt`, and `nemo-relay`.

5. **Dedicated Console Script Entrypoint:**
   - *Options:* (A) Provide `[project.scripts]` `nomos-mcp-serve = "nomos.mcp_server.main:main"` (or `nomos-council`) alongside `python -m nomos.mcp_server` vs. (B) module invocation `python -m nomos.mcp_server` only.
   - *Committee Recommendation:* **Option A** — gives operators a clean CLI replacement for `nat mcp serve` while containers run `python -m nomos.mcp_server --host ...`.
