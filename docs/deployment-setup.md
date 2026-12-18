<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Nomos Deployment Setup Crash Course

This document explains the deployment knobs in Nomos, where they live, how they
flow into running services, and which values are one-shot deployment controls
versus persistent runtime configuration.

The main entrypoint is:

```bash
NVIDIA_API_KEY=nvapi-... ./scripts/deploy_stack.sh
```

Generate `NVIDIA_API_KEY` by opening the [Build/API page](https://build.nvidia.com/)
for any configured model and choosing **Generate API Key**. These NVIDIA API
Catalog NIM inference endpoints are intended for evaluation and trial use. For
production deployments, use a self-hosted NVIDIA NIM endpoint or configure
another production-suitable inference backend, such as the documented
direct-provider alternatives. Review the
[NVIDIA API Trial Terms](https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf)
before relying on the hosted API Catalog endpoints.

The default council config and the commented mixed-model example require
only `NVIDIA_API_KEY`. To use the commented
direct-vendor alternatives, replace the active `llm_backends`, update every
`members[].backend`, `chairman.backend`, and `code_review.backend` reference,
and set the matching provider key. For the local Compose/Kind bootstrappers,
set `ALLOW_MISSING_NVIDIA_API_KEY=1` only if no active backend uses NVIDIA. See
[Anthropic authentication](https://platform.claude.com/docs/en/manage-claude/authentication)
and the [OpenAI quickstart](https://developers.openai.com/api/docs/quickstart).
For a self-hosted NIM or compatible model server, follow
[Deploy Nomos with Self-Hosted Models](self-hosted-models.md).

`DEPLOY_TARGET` defaults to `kind`. That path requires Docker, Kind, kubectl,
and Helm. If you only want Docker Compose, make the target explicit:

```bash
NVIDIA_API_KEY=nvapi-... DEPLOY_TARGET=compose ./scripts/deploy_stack.sh
```

The script creates `deploy/.env` when missing, keeps it at `0600`, generates
local secrets, deploys services, creates or verifies the default agent account,
and stores `NOMOS_AGENT_ID`/`NOMOS_AUTH_TOKEN` when it mints a new token.

If a Kind cluster already has a pre-created `nomos/nomos-secrets` Secret and
you do not want a host-local env file, use:

```bash
KIND_USE_EXISTING_SECRET_ONLY=1 ./scripts/deploy_stack.sh
```

That path validates the existing Secret and patches newly minted agent tokens
back into the Kubernetes Secret instead of writing `deploy/.env`. For
Helm-owned Secrets, it reuses live Secret data through a temporary `0600` Helm
values file that is deleted after the upgrade. For Secrets created outside
Helm, it deploys with `secrets.create=false`.

For subsequent runs after `deploy/.env` contains `NVIDIA_API_KEY`, this is
enough:

```bash
./scripts/deploy_stack.sh
```

For local Docker Compose or a remote machine you access through a tunnel:

```bash
DEPLOY_TARGET=compose ./scripts/deploy_stack.sh
```

To start the demo UI:

```bash
DEPLOY_TARGET=compose WITH_DEMO=1 ./scripts/deploy_stack.sh
```

Authenticated demo commands and directly reachable remote MCP clients use the
[Compose mTLS setup](mtls.md#development-compose-deployment).

After deployment, run the post-deploy validation ladder before connecting
agents:

```bash
uv run ./scripts/run_test_suite.py \
  --suite grpc-live \
  --suite mcp-live \
  --require-deployed
```

Then run the low-risk live MCP tests. Use `NOMOS_AUTH_TOKEN` as the HTTP
bearer for the Council Gateway and as authorization metadata for the gRPC
bridge. See [Council MCP validation](council-mcp-validation.md) for the full
checklist.

## Mental Model

There are five layers of configuration:

1. Shell environment
   - One-shot deployment controls, for example `DEPLOY_TARGET=compose`,
     `WITH_DEMO=1`, `SKIP_BUILD=1`.
   - Values exported in the shell generally win over persisted values.

2. `deploy/.env`
   - Persistent host-local deployment configuration.
   - Created and updated by `scripts/deploy_stack.sh`.
   - Contains generated passwords/tokens, API keys, public host, dashboard
     credentials, and selected runtime settings.
   - Do not commit this file.
   - Not used when `KIND_USE_EXISTING_SECRET_ONLY=1`.

3. Compose files
   - `deploy/docker-compose.yml`
   - `deploy/docker-compose.redis-sentinel.yml`
   - Optional extra files from `COMPOSE_EXTRA_FILES`.
   - These turn env values into container env vars, port publishes, volumes,
     profiles, and service dependencies.

4. Helm values and Kubernetes Secrets
   - `deploy/kubernetes/nomos/values.yaml`
   - `deploy/kubernetes/kind-values.yaml`
   - `scripts/deploy_stack.sh` renders a temporary secret values file from
     `deploy/.env` for Kind.
   - With `KIND_USE_EXISTING_SECRET_ONLY=1`, the script uses the existing
     `nomos-secrets` Secret instead of `deploy/.env`. Helm-owned Secrets remain
     Helm-managed; non-Helm-owned Secrets are referenced with
     `secrets.create=false`.
   - Chart templates turn values into Services, Deployments, StatefulSets,
     PVCs, NetworkPolicies, ConfigMaps, and Secret references.

5. Application config files
   - `configs/local_council_catalog.yaml`
   - `configs/council.yaml`
   - `deploy/dynamic-config/`
   - These contain `${ENV_VAR}` placeholders. At runtime, the Python config
     loader resolves those placeholders from the container environment.

## Configuration Precedence

For values read by `scripts/deploy_stack.sh` through `current_value` or
`current_or_default`, precedence is:

1. Shell environment variable.
2. `deploy/.env` value.
3. Script default.

Not every deployment control is read from `deploy/.env`. The safest rule:

- Use shell variables for one-shot controls like `DEPLOY_TARGET`, `WITH_DEMO`,
  `WITH_AGENT_SIGNUP`, `WITH_OPA`, `EXECUTOR_PROFILE`, `SKIP_BUILD`,
  `SKIP_ACCOUNT`, and most `KIND_*` toggles.
- Use `deploy/.env` for persistent runtime values like passwords, API keys,
  public host, ports, signup settings, dashboard credentials, and Redis
  topology.

`COMPOSE_REDIS_TOPOLOGY` is a special case: it is read from either the shell or
`deploy/.env`, and defaults to `sentinel`.

## Main Deployment Commands

### Docker Compose, Remote Host

```bash
DEPLOY_TARGET=compose ./scripts/deploy_stack.sh
```

Starts:

- Redis Sentinel topology by default.
- OPA, unless `WITH_OPA=0`.
- Council.
- Council Gateway and Monitor dashboard.
- gRPC proxy.
- Agent signup, unless `WITH_AGENT_SIGNUP=0`.
- The selected executor profile, default `executor-openshell`.
- Demo UI only when `WITH_DEMO=1`.

### Docker Compose With Demo

```bash
DEPLOY_TARGET=compose WITH_DEMO=1 ./scripts/deploy_stack.sh
```

The demo publishes `${DEMO_PORT:-8000}:8000`. The base configuration serves the
UI and connectivity checks. Use the [mTLS overlay](mtls.md#development-compose-deployment)
for authenticated demo commands on the Compose network.

### Docker Compose Standalone Redis

Use only when a single Redis process is acceptable:

```bash
DEPLOY_TARGET=compose COMPOSE_REDIS_TOPOLOGY=standalone ./scripts/deploy_stack.sh
```

Or persist it:

```bash
COMPOSE_REDIS_TOPOLOGY=standalone
```

in `deploy/.env`.

### Kind

```bash
./scripts/deploy_stack.sh
```

`DEPLOY_TARGET` defaults to `kind`. The Kind path:

- Creates the Kind cluster when missing, unless `KIND_CREATE_CLUSTER=0`.
- Builds and loads local images, unless `SKIP_BUILD=1`.
- Installs the Helm chart with `deploy/kubernetes/kind-values.yaml`.
- Disables the chart's Ingress objects unless the cluster already has the `nginx`
  `IngressClass`, an `ingress-ready=true` node *and* host ports 80/443 mapped on
  the control-plane node — all of which come from
  `deploy/kubernetes/scripts/kind-up.sh` and `kind-cluster.yaml`. A cluster this
  script created cannot gain the host port mappings later, so installing
  ingress-nginx on it (for example by running `kind-up.sh` against it) does not
  make the hostnames reachable; recreate it with `kind-up.sh` for hostname ingress.
- Creates or syncs the `nomos-secrets` Secret, unless
  `KIND_USE_EXISTING_SECRET_ONLY=1`.
- Creates the default agent account, unless `SKIP_ACCOUNT=1`.
- Starts local port-forwards, unless `KIND_PORT_FORWARD=0`.

Kind uses `deploy/kubernetes/kind-values.yaml`, which does not set `demo`, so the
chart default `demo.enabled=false` applies. **The demo UI is a Compose-only
service:** the chart carries `demo.*` values, Secret keys and NetworkPolicies but
no demo Deployment or Service, so setting `demo.enabled=true` renders no
workload. Use `WITH_DEMO=1` with `DEPLOY_TARGET=compose` for the demo.

### Kind With Pre-Created Secret

Use this path for clusters where secrets are already published to
Kubernetes and no local `deploy/.env` should be written:

```bash
KIND_USE_EXISTING_SECRET_ONLY=1 ./scripts/deploy_stack.sh
```

The Secret must already exist as `nomos/nomos-secrets` and must contain
non-empty runtime keys for Redis, the shipped NVIDIA-backed council config,
monitor, signup, and account integrity. If the default agent account already
exists but the raw token is missing from the Secret, rotate intentionally:

```bash
KIND_USE_EXISTING_SECRET_ONLY=1 AGENT_FORCE_ROTATE=1 ./scripts/deploy_stack.sh
```

## Post-Deploy Validation

The deployment is not ready for agent integration until the external MCP path is
proven. Use [Council MCP Validation](council-mcp-validation.md) as the canonical
checklist.

Minimum Kind or Compose validation:

```bash
curl -fsS http://127.0.0.1:9901/healthz | python3 -m json.tool
curl -fsS http://127.0.0.1:9907/v1/health | python3 -m json.tool

uv run ./scripts/run_test_suite.py \
  --suite grpc-live \
  --suite mcp-live \
  --require-deployed
```

The live MCP suite discovers the local Council Gateway on port 9900, or uses
`COUNCIL_GATEWAY_PORT` to discover a different port. Set `NOMOS_MCP_LIVE_URL` to
test an explicit MCP endpoint. The MCP suite can run while the Monitor
dashboard is offline.

Compose-only deep validation:

```bash
uv run --env-file deploy/.env python scripts/test_smoke.py
uv run --env-file deploy/.env python scripts/test_live_e2e.py
```

The Compose-only scripts expect host Redis access and a Docker executor
container name. The environment file must come from the same Compose deployment
being tested. For Kind, keep to the portable MCP and gRPC tests unless you add
matching port-forwards and container lookup logic.

The smoke and end-to-end scripts send the agent account token as the HTTP
bearer credential. Set `NOMOS_MCP_URL` to the intended Council endpoint and
use HTTPS for remote connections. For local HTTP, use a loopback address such
as the standard Kind port-forward at `http://127.0.0.1:9900/mcp`. If your
environment uses an HTTP proxy, include `localhost,127.0.0.1,::1` in `NO_PROXY`
so the request stays local.

## Deployment Control Flags

These are evaluated by `scripts/deploy_stack.sh`.

| Variable | Default | Where It Lives | Effect |
|---|---:|---|---|
| `DEPLOY_TARGET` | `kind` | Shell | Selects `kind`/`kubernetes` or `compose`/`docker` path. |
| `ENV_FILE` | `deploy/.env` | Shell | Persistent env file used by deploy script. |
| `WAIT_TIMEOUT_SECONDS` | `240` | Shell | Health and rollout wait timeout. |
| `SKIP_BUILD` | `0` | Shell | Reuse existing images. |
| `SKIP_ACCOUNT` | `0` | Shell | Skip agent account creation. |
| `WITH_OPA` | `1` | Shell | Compose: start bundled OPA and set `COUNCIL_OPA_ENABLED=true`. |
| `WITH_AGENT_SIGNUP` | `1` | Shell | Compose: start signup UI/API. |
| `WITH_DEMO` | `0` | Shell | Compose: start demo UI. |
| `EXECUTOR_PROFILE` | `executor-openshell` | Shell | Compose profile/service to start. |
| `AGENT_ID` | `agent-developer` | Shell | Account to create if absent. |
| `AGENT_ROLE` | `developer` | Shell | Account role: `readonly`, `developer`, `operator`, `admin`, `demo`. |
| `AGENT_COUNCILS` | `council-prod` | Shell | Comma-separated council memberships. |
| `AGENT_DISPLAY_NAME` | `$AGENT_ID` | Shell | Display name for created account. |
| `AGENT_FORCE_ROTATE` | `0` | Shell | Rotate token when account already exists. |

## Compose-Specific Controls

| Variable | Default | Where It Lives | Effect |
|---|---:|---|---|
| `COMPOSE_FILE` | `deploy/docker-compose.yml` | Shell | Base Compose file. |
| `COMPOSE_REDIS_TOPOLOGY` | `sentinel` | Shell or `deploy/.env` | `sentinel` adds the Redis Sentinel override; `standalone` keeps one Redis. |
| `COMPOSE_REDIS_SENTINEL_FILE` | `deploy/docker-compose.redis-sentinel.yml` | Shell | Override file for Redis HA/Sentinel. |
| `COMPOSE_EXTRA_FILES` | empty | Shell | Colon-separated extra Compose override files. |
| `COMPOSE_PROJECT_NAME` | derived from Compose project | Shell | Compose project/container name prefix. |

`scripts/deploy_stack.sh` starts Redis first. In Sentinel mode it starts:

- `redis`
- `redis-1`
- `redis-2`
- `redis-sentinel-1`
- `redis-sentinel-2`
- `redis-sentinel-3`

Then it starts OPA, the Council Service, the Council Gateway, Monitor, and the
selected gRPC, signup, executor, and demo workloads.

## Kind and Helm Controls

| Variable | Default | Where It Lives | Effect |
|---|---:|---|---|
| `KIND_CLUSTER_NAME` | `nomos` | Shell | Kind cluster name. |
| `KIND_CONTEXT` | `kind-$KIND_CLUSTER_NAME` | Shell | kubectl/helm context. |
| `KIND_NAMESPACE` | `nomos` | Shell | Kubernetes namespace. |
| `KIND_CREATE_CLUSTER` | `1` | Shell | Create Kind cluster if missing. |
| `KIND_VALUES_FILE` | `deploy/kubernetes/kind-values.yaml` | Shell | Values file layered on chart defaults. |
| `KIND_CHART_DIR` | `deploy/kubernetes/nomos` | Shell | Helm chart path. |
| `KIND_BUILD_SCRIPT` | `deploy/kubernetes/scripts/build-kind-images.sh` | Shell | Image build/load script. |
| `KIND_SECRET_NAME` | `nomos-secrets` | Shell | Existing/created Secret name. |
| `HELM_RELEASE` | `nomos` | Shell | Helm release name and resource prefix. |
| `KIND_ROLLOUT_RESTART` | `1` | Shell | Restart deployments after Helm so same-tag local images refresh. |
| `KIND_USE_EXISTING_SECRET_ONLY` | `0` | Shell | Use an existing Kind Secret and do not create/update `deploy/.env`. |
| `KIND_PORT_FORWARD` | `1` | Shell | Start local port-forwards. |
| `KIND_PORT_FORWARD_ADDRESS` | `127.0.0.1` | Shell | Bind address for kubectl port-forward. |
| `KIND_PORT_FORWARD_DIR` | `/tmp/nomos-kind-$KIND_CLUSTER_NAME-port-forwards` | Shell | Port-forward pid/log directory. |
| `KIND_PORT_FORWARD_TIMEOUT_SECONDS` | `20` | Shell | Port-forward wait timeout. |
| `KIND_PORT_FORWARD_GATEWAY` | `1` | Shell | Forward MCP on `COUNCIL_GATEWAY_PORT`, through the Gateway when deployed or through the Council Service otherwise. |
| `KIND_PORT_FORWARD_MONITOR` | `1` | Shell | Forward the Monitor dashboard port. |
| `KIND_PORT_FORWARD_GRPC` | `1` | Shell | Forward council gRPC proxy. |
| `KIND_PORT_FORWARD_AGENT_SIGNUP` | `1` | Shell | Forward signup UI/API. |
| `KIND_PORT_FORWARD_DEMO` | `$WITH_DEMO` (so `0`) | Shell | Forward demo UI. |
| `KIND_PORT_FORWARD_EXECUTOR` | `1` | Shell | Forward executor. |
| `KIND_FORWARD_MONITOR_PORT` | `MONITOR_PORT` or `9901` | Shell or `deploy/.env` via `current_or_default` | Local forwarded monitor port. |
| `KIND_FORWARD_GRPC_PORT` | `COUNCIL_GRPC_PORT` or `9904` | Shell or `deploy/.env` via `current_or_default` | Local forwarded gRPC port. |
| `KIND_FORWARD_AGENT_SIGNUP_PORT` | `AGENT_SIGNUP_PORT` or `9905` | Shell or `deploy/.env` via `current_or_default` | Local forwarded signup port. |
| `KIND_FORWARD_DEMO_PORT` | `DEMO_PORT` or `8000` | Shell or `deploy/.env` via `current_or_default` | Local forwarded demo port. |
| `KIND_FORWARD_EXECUTOR_PORT` | `EXECUTOR_OPENSHELL_PORT` or `9907` | Shell or `deploy/.env` via `current_or_default` | Local forwarded executor port. |

## Persistent `deploy/.env` Values

`scripts/deploy_stack.sh` creates `deploy/.env` if missing and keeps it at
`0600`. These values are host-local and should not be committed.

| Variable | Generated? | Used By | Effect |
|---|---:|---|---|
| `NVIDIA_API_KEY` | No | Council | Required by the NVIDIA API Catalog NIM inference endpoints. |
| `ANTHROPIC_API_KEY` | No | Council | Used only after activating the matching commented Anthropic backends. |
| `OPENAI_API_KEY` | No | Council | Used only after activating the matching commented OpenAI backend. |
| `SYSTEM_ONE_API_KEY` | No | Council | Key for an operator-supplied system one endpoint (`COUNCIL_SYSTEM_ONE_PROVIDER=external`). The `nemotron` provider uses `NVIDIA_API_KEY` instead. See [system one](system-one.md). |
| `REDIS_PASSWORD` | Yes | Redis, council, signup, executors | Redis auth password. |
| `COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY` | Yes | Council, signup, account CLI | HMAC key for account-critical Redis state. |
| `COUNCIL_MANAGEMENT_TOKEN` | Yes | Council | Required for mutating dynamic-council MCP tools. |
| `MONITOR_INTERNAL_TOKEN` | Yes | Council, monitor | Internal telemetry auth from council to monitor. |
| `MONITOR_REDIS_PASSWORD` | Yes | Redis, Sentinel, Monitor | Separate password for Monitor's read-only telemetry account. |
| `MONITOR_DASHBOARD_USER` | Defaults `admin` | Monitor | Browser dashboard basic-auth user. |
| `MONITOR_DASHBOARD_PASSWORD` | Yes | Monitor | Browser dashboard basic-auth password. |
| `NOMOS_SIGNUP_ADMIN_USER` | Defaults `admin` | Signup | Signup admin user. |
| `NOMOS_SIGNUP_ADMIN_PASSWORD` | Yes | Signup | Signup admin password. |
| `DEMO_AUTH_USER` | Defaults `demo` | Demo | Demo UI/API basic-auth user. |
| `DEMO_AUTH_PASSWORD` | Yes | Demo | Demo UI/API basic-auth password. |
| `NOMOS_PUBLIC_HOST` | Auto-detected | Deploy output | Host/IP shown for browser and other non-loopback service endpoints. |
| `COUNCIL_OPA_ENABLED` | Defaults `true` | Council | Enable council-side OPA callout. |
| `COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE` | Depends on profile | Council | Allow plain evidence instead of certified executor evidence. |
| `NOMOS_DEPLOY_PROFILE` | Defaults `dev` | Council, monitor, signup | Deployment profile. `prod`/`production` is normalized to `alpha`. |
| `NOMOS_ALPHA_ALLOW_PUBLIC_BIND` | Profile-dependent | Council | Allows public bind in alpha profile. |
| `NOMOS_AGENT_ID` | After account creation | Demo, Kind Secret | Created account ID. |
| `NOMOS_AUTH_TOKEN` | After account creation | Demo, clients | Created account token. |

Compose selects Redis for Monitor and passes through `MONITOR_STATS_STREAM`
and `MONITOR_LEDGER_PATHS` from `deploy/.env`. The service overlay selects
the API ledger and passes through the URL, agent token and Council list.
For other settings, such as `MONITOR_LATENCY_TARGETS_MS`, add the variable
to the Monitor service's `environment` in a Compose override listed in
`COMPOSE_EXTRA_FILES`.

Optional settings and their defaults:

| Variable | Default | Used By | Effect |
|---|---:|---|---|
| `COUNCIL_CONFIG_FILE` | `../configs/council.yaml` | Compose council mount | Alternate static mount; does not replace the live dynamic profile. See [changing the council model configuration](#changing-the-council-model-configuration). |
| `COMPOSE_REDIS_TOPOLOGY` | `sentinel` | Deploy script | Select Compose Redis topology. |
| `REDIS_SENTINEL_SERVICE_NAME` | `nomos-master` | Compose Sentinel | Sentinel master name. |
| `COUNCIL_OPA_URL` | `http://opa:8181` | Council | External/custom OPA URL. |
| `COUNCIL_OPA_DECISION_PATH` | `/v1/data/nomos/intent/decision` | Council | OPA decision API path. |
| `COUNCIL_OPA_POLICY_ID` | `strict-shell` | Council | Default OPA policy ID. |
| `GIT_WORKFLOW_COUNCIL_OPA_POLICY_ID` | `git-workflow-local` | Council | Git workflow OPA policy ID. |
| `COUNCIL_OPA_TIMEOUT_MS` | `500` | Council | OPA timeout. |
| `COUNCIL_OPA_FAIL_CLOSED` | `true` | Council | Deny if OPA is unavailable. |
| `COUNCIL_WORKFLOW_MAX_CONCURRENCY` | `8` | Council | Requests run at once per council MCP tool, per replica; `0` removes the cap. See [council capacity settings](#council-capacity-settings). |
| `COUNCIL_SYSTEM_ONE_ENABLED` | `false` | Council | Level 1 of [system one](system-one.md): pre-council attestations shown to the council and recorded in the ledger. |
| `COUNCIL_SYSTEM_ONE_FAST_PATH` | `false` | Council | Level 2: read-only writs without the council. Requires `COUNCIL_SYSTEM_ONE_ENABLED=true`. |
| `COUNCIL_SYSTEM_ONE_MUTATION_FAST_PATH` | `false` | Council | Level 3: low-risk mutation writs without the council. Requires `COUNCIL_SYSTEM_ONE_FAST_PATH=true`. |
| `COUNCIL_SYSTEM_ONE_MUTATION_ESCALATE` | `true` | Council | What the fast paths refuse goes to the council. `false`: system one's refusal is final (policy rules, the threshold floor and packaged files still go to the council). Requires `COUNCIL_SYSTEM_ONE_MUTATION_FAST_PATH=true`. |
| `COUNCIL_SYSTEM_ONE_INCLUDE_EVIDENCE` | `false` | Council | Send the request's labelled evidence to system one and ask the evidence questions. |
| `COUNCIL_SYSTEM_ONE_PROVIDER` | `nemotron` | Council, deploy script | System one backend: `nemotron` (key `NVIDIA_API_KEY`) or `external` (key `SYSTEM_ONE_API_KEY`; set the base URL and model too). |
| `COUNCIL_SYSTEM_ONE_MODEL` | provider default | Council, deploy script | Pinned system one model version (never a floating alias). Required with the `external` provider. |
| `COUNCIL_SYSTEM_ONE_BASE_URL` | provider default | Council, deploy script | System one endpoint. Required with the `external` provider. See [Choosing which system one](system-one.md#choosing-which-system-one). |
| `COUNCIL_SYSTEM_ONE_TIMEOUT_MS` | `1500` | Council | System one request timeout; a system one failure sends the intent to the council. |
| `COUNCIL_SYSTEM_ONE_CATALOG_PATH` | `/bootstrap-config/attestation_questions.yaml` (Helm mount); `/app/configs/attestation_questions.yaml` in Compose (image copy) | Council | Question catalog system one answers. If the file is missing, system one is off and the council logs a warning. |
| `OPA_IMAGE` | `openpolicyagent/opa:latest` | Compose OPA | OPA image. |
| `OPA_POLICY_DIR` | `../policies` | Compose OPA | Policy directory mounted into OPA. |
| `OPA_LOG_LEVEL` | `info` | Compose OPA | OPA log level. |
| `MONITOR_PORT` | `9901` | Compose, deploy output | Monitor dashboard port. |
| `COUNCIL_GATEWAY_PORT` | `9900` | Compose, Kind port-forward, signup | Published or forwarded Council Gateway port. |
| `COUNCIL_GATEWAY_TLS_BIND_ADDR` | `127.0.0.1` | Compose mTLS overlay | Host address for the Gateway TLS listener. |
| `COUNCIL_GATEWAY_AUTH_REQUESTS_PER_SECOND` | `200` | Compose Gateway | Aggregate rate of MCP requests admitted to authentication, per Gateway. |
| `COUNCIL_GATEWAY_AUTH_BURST` | `400` | Compose Gateway | Extra requests admitted in a burst before the Gateway returns HTTP 429. |
| `MONITOR_LEDGER_PATHS` | `/app/ledger/*.jsonl` | Monitor | Ledger files used by the dashboard. In file mode a Council selection includes files whose genesis records name that Council as creator and declare its native chain ID (`ledger-<council_id>`). All Councils also includes older files without that identity. Filenames do not determine Council membership. |
| `MONITOR_LEDGER_SOURCE` | `files` | Monitor | `files` reads `MONITOR_LEDGER_PATHS`; `api` reads the ledger through the council's `council_ledger_page` tool, so the monitor needs no ledger volume. The Helm chart sets `api` in service deployments. |
| `MONITOR_LEDGER_COUNCILS` | empty | Monitor | Comma-separated additional Council IDs that every dashboard user may read in API mode. By default the selector filters the upstream default Council. In Helm, set `monitor.ledgerCouncils`. |
| `MONITOR_LEDGER_API_URL` | Council host of `MONITOR_UPSTREAM` | Monitor | Base URL of the council's tool endpoint, used when the ledger source is `api`. |
| `MONITOR_LEDGER_API_TOKEN` | Empty | Monitor | Bearer credential for a read-only bridge. For a direct Council connection use `MONITOR_LEDGER_AGENT_TOKEN` with a scoped ledger reader account over verified HTTPS. |
| `MONITOR_STATS_SOURCE` | `inline` | Monitor | `inline` receives HTTP timing and outcomes. Use `redis` for caller and decision details. |
| `MONITOR_STATS_STREAM` | `nomos:council:telemetry` | Monitor | Redis stream read when the stats source is `redis`. Must match the council's `telemetry.redis_stream` with its key prefix. |
| `MONITOR_LATENCY_TARGETS_MS` | Empty | Monitor | Expected p95 per council stage, for example `total=15000,auth=50,request=20000`. Keys are stage names, `request` for the request latency cards, and `llm_call` for the actor table. A figure turns amber above its target and red above twice it. With none set the dashboard colours no latency. |
| `REDIS_BIND_ADDR` | `0.0.0.0` | Compose Redis | Host bind address. |
| `REDIS_PORT` | `6379` | Compose Redis, output | Host Redis port. |
| `OPA_BIND_ADDR` | `0.0.0.0` | Compose OPA | Host bind address. |
| `OPA_PORT` | `8181` | Compose OPA | Host OPA port. |
| `AGENT_SIGNUP_BIND_ADDR` | `0.0.0.0` | Compose signup | Host bind address. |
| `AGENT_SIGNUP_PORT` | `9905` | Compose signup | Host signup port. |
| `COUNCIL_GRPC_BIND_ADDR` | `127.0.0.1` | Compose gRPC | Host bind address. Use verified TLS on both bridge hops before sharing the listener. |
| `COUNCIL_GRPC_PORT` | `9904` | Compose gRPC | Host gRPC port. |
| `DEMO_PORT` | `8000` | Compose demo | Host demo port. |
| `EXECUTOR_DEFAULT_PORT` | `9902` | Compose executor-default | Host default executor port. |
| `EXECUTOR_OPENSHELL_PORT` | `9907` | Compose executor-openshell | Host OpenShell executor port. |
| `EXECUTOR_UID` | profile-dependent | Compose executors | Container user ID. |
| `EXECUTOR_GID` | profile-dependent | Compose executors | Container group ID. |
| `NOMOS_SIGNUP_COUNCIL_ID` | `council-prod` | Signup | Default signup council. |
| `NOMOS_SIGNUP_ALLOWED_COUNCILS` | `council-prod` | Signup | Allowed signup councils. |
| `NOMOS_SIGNUP_DEFAULT_ROLE` | `developer` | Signup | Default signup role. |
| `NOMOS_SIGNUP_ALLOWED_ROLES` | `readonly,developer` | Signup | Allowed signup roles. |
| `NOMOS_REDIS_PREFIX` | `nomos:` | Signup/account CLI | Redis key prefix. |
| `DEMO_AUTH_USER` | `demo` | Demo | Override demo HTTP Basic auth username. |
| `DEMO_AUTH_PASSWORD` | generated | Demo | Override demo HTTP Basic auth password. |
| `NOMOS_EXECUTOR_URL` | `http://executor-openshell:9906` | Demo | Executor URL used by demo. |
| `NOMOS_AUTH_TOKEN_K8S_ADMIN` | empty | Demo | Optional demo persona token. |
| `NOMOS_AUTH_TOKEN_K8S_DEV` | empty | Demo | Optional demo persona token. |
| `NOMOS_AUTH_TOKEN_K8S_READONLY` | empty | Demo | Optional demo persona token. |

## Compose Service Propagation

### Redis

Base Compose starts one Redis service:

- `REDIS_PASSWORD` -> `redis-server --requirepass`.
- `REDIS_BIND_ADDR` and `REDIS_PORT` -> host port publish.
- `redis-data` volume -> `/data`.

Sentinel override adds:

- `redis-1`, `redis-2`
- `redis-sentinel-1`, `redis-sentinel-2`, `redis-sentinel-3`
- `redis-data-1`, `redis-data-2`

Sentinel variables:

| Variable | Default | Propagation |
|---|---:|---|
| `REDIS_SENTINEL_SERVICE_NAME` | `nomos-master` | Redis nodes, Sentinel processes, client env. |
| `REDIS_SENTINEL_DOWN_AFTER_MS` | `5000` | Sentinel config. |
| `REDIS_SENTINEL_FAILOVER_TIMEOUT_MS` | `30000` | Sentinel config. |
| `REDIS_CONNECT_TIMEOUT_MS` | `1000` | Council/signup/executor client env. |
| `REDIS_COMMAND_TIMEOUT_MS` | `1000` | Council/signup/executor client env. |

Client env in Sentinel mode:

- Council receives `COUNCIL_REDIS_MODE=sentinel`,
  `COUNCIL_REDIS_SENTINEL_SERVICE_NAME`, and
  `COUNCIL_REDIS_SENTINEL_NODES`.
- Signup receives `NOMOS_SIGNUP_REDIS_MODE=sentinel`,
  `NOMOS_SIGNUP_REDIS_SENTINEL_SERVICE_NAME`, and
  `NOMOS_SIGNUP_REDIS_SENTINEL_NODES`.
- Executors receive `EXECUTOR_REDIS_MODE=sentinel`,
  `EXECUTOR_REDIS_SENTINEL_SERVICE_NAME`, and
  `EXECUTOR_REDIS_SENTINEL_NODES`.

The application config model validates that Sentinel mode has both a master
name and at least one Sentinel node.

### Council

Compose service: `council`

Important propagation:

- `NOMOS_DEPLOY_PROFILE` -> app deployment profile.
- `NOMOS_ALPHA_ALLOW_PUBLIC_BIND` -> production/alpha preflight behavior.
- `NVIDIA_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` -> LLM backends.
- Redis env -> `configs/council.yaml` `redis:` block.
- OPA env -> `configs/council.yaml` `opa:` behavior.
- Telemetry env -> monitor latency side channel.
- `COUNCIL_WORKFLOW_MAX_CONCURRENCY` -> requests the MCP worker runs at once per
  council tool.
- `COUNCIL_CATALOG_PATH=/app/dynamic-config/local_council_catalog.yaml`.
- `COUNCIL_DYNAMIC_PROFILE_DIR=/app/dynamic-config/councils`.
- `COUNCIL_DYNAMIC_LEDGER_DIR=/app/ledger`.
- `COUNCIL_MANAGEMENT_TOKEN` -> dynamic-council mutation auth.
- `COUNCIL_PUBLIC_KEY_EXPORT_PATH=/app/public-keys/council.pub`.

Important volumes:

- `${COUNCIL_CONFIG_FILE:-../configs/council.yaml}` -> `/app/configs/council.yaml:ro`
- `council-keys` -> `/app/keys`
- `council-public-keys` -> `/app/public-keys`
- `council-ledger` -> `/app/ledger`
- `./dynamic-config` -> `/app/dynamic-config`

### Council Gateway and Monitor

The Council Gateway is the NGINX entry point for MCP. The Council Service runs
the MCP tools and evaluates requests. Monitor serves the dashboard and ledger
views. Docker Compose publishes the Council Gateway on port 9900 and Monitor
on port 9901 by default. Helm enables the Gateway as a ClusterIP Service. To
offer a Gateway-backed URL outside the cluster, configure external HTTPS
routing. Clients authenticate with their enrolled account tokens.

```mermaid
flowchart LR
    Client["MCP client, gRPC bridge, or demo"] --> Gateway["Council Gateway"]
    Gateway --> Council["Council Service"]
    Council --> Redis["Redis decision telemetry"]
    Redis --> Monitor["Monitor"]
    Monitor -->|API-backed audit reads| Council
```

For a Compose upgrade from Monitor's former MCP proxy, move clients from port
9901 to the Council Gateway port (`COUNCIL_GATEWAY_PORT`, default 9900). Keep
dashboard links on the Monitor port (`MONITOR_PORT`, default 9901). Helm
clients already using the Council Gateway keep their existing MCP URL.

The Gateway carries the full MCP request body, including base64-encoded
packaged files. Helm preserves the existing 1 MiB Gateway limit. If you are
moving Helm clients from Monitor's former proxy and they send larger requests,
set a budget such as `councilGateway.maxRequestBodySize: "8m"` before upgrading.
Compose preserves its former proxy behavior with a default of `0` (unlimited).
Set `COUNCIL_GATEWAY_MAX_BODY_SIZE=8m` to apply a limit there. Size any limit
for the encoded JSON body and check the limits at each ingress in front of the
Gateway. NGINX returns HTTP 413 for a request above its configured limit.

### Monitor telemetry access

The Council Service writes decision telemetry to Redis. Monitor connects as
`nomos-monitor` and reads the configured stream. The bundled Redis nodes grant
that account `XREVRANGE` on the literal telemetry key and its `:preauth`
companion. In Sentinel deployments,
the accompanying Sentinel account can discover the primary with
`SENTINEL MASTERS`. Monitor receives the reader password only.

- **Compose:** `scripts/deploy_stack.sh` and `deploy/scripts/compose-up.sh`
  generate `MONITOR_REDIS_PASSWORD` in `deploy/.env`. For direct Compose
  commands, supply a generated password distinct from `REDIS_PASSWORD`. The
  reader and the Redis ACL both use `MONITOR_STATS_STREAM`, which defaults
  to `nomos:council:telemetry`.
- **Helm:** When Monitor reads Redis and Helm creates the Secret, set two
  distinct, deployment-specific passwords in private values. Use
  `secrets.stringData.redisPassword` for Redis and the Council Service, and
  `secrets.stringData.monitorRedisPassword` for Monitor's read-only account.
  Helm rejects blank passwords and the bundled development defaults for these
  two settings. If you manage the Secret yourself, supply `REDIS_PASSWORD`
  and `MONITOR_REDIS_PASSWORD` there. With separate component Secrets, use the
  same reader password in Redis and Monitor. If upgrading from a deployment
  that used the bundled Redis password, coordinate its rotation across Redis
  and its clients before enabling this configuration. Kind bootstrap generates
  both passwords on fresh installs. Bundled Redis and Sentinel provision the
  ACL on startup using the same `monitor.statsStream` key as Monitor, with the
  `nomos:` prefix.
- **Custom Redis:** Provision a named ACL user with the same command and key
  restrictions on every eligible primary. For custom credentials, set
  `MONITOR_REDIS_USERNAME` and `MONITOR_REDIS_PASSWORD`. Sentinel discovery
  uses those credentials by default and supports independent
  `MONITOR_REDIS_SENTINEL_USERNAME` and `MONITOR_REDIS_SENTINEL_PASSWORD`.

For bundled Redis, use only ASCII letters, digits, colons, periods, underscores,
slashes, and hyphens in the telemetry stream key. Helm rejects an unsupported
`monitor.statsStream` before applying the chart. In Compose, an unsupported
`MONITOR_STATS_STREAM` leaves Redis running and logs that Monitor telemetry is
disabled. Set the same supported key on the Council writer and the Monitor reader
before enabling that feed.

Monitor also tries to read up to 100 recent authentication refusals from
`<telemetry stream>:preauth`. Without read access to the second key, for example
during an ACL upgrade, Monitor shows that refusals
are unavailable and continues to display decisions from the main stream.

The dashboard shows completed reviews from the configured stream, including
reviews submitted directly to the Council Service. Dashboard credentials grant
access to the whole stream displayed there. Give them only to people who may
view those reviews. Helm requires a deployment-specific dashboard password in
both `redis` and `inline` modes. Monitor also requires one whenever Redis
telemetry is selected. It refuses to start if `MONITOR_DASHBOARD_PASSWORD` is
missing, blank, or a known development default. The Compose and Kind bootstrap
scripts generate a password when none is set. For direct `docker compose`
commands, put a generated value in your private environment file before
starting the stack.

If Monitor cannot initialize its selected Redis reader or read its stream, the
dashboard shows **telemetry unavailable**.
The metrics, recent requests, and CSV endpoints return HTTP 503 with
`{"error": "stats_unavailable"}`. The dashboard shell and audit views remain
available. A readable stream with no activity still returns zero. The `inline`
stats source counts HTTP receipts that include a Council outcome. Older
timing-only samples contribute only to timing tables. Neither source observes
client transport failures. Requests refused before an intent exists count
toward requests and errors but do not contribute to latency percentiles.

An MCP request that fails between the Gateway and the Council Service has no
Council review record. A quiet Monitor dashboard can therefore coincide with
Gateway upstream failures. The Gateway's `/healthz` responds locally. When MCP
clients see errors such as HTTP 502 or 504, check the Gateway logs alongside
Council readiness. For example, from the repo root in Compose or from the
deployment namespace in Kubernetes:

```sh
docker compose --env-file deploy/.env -f deploy/docker-compose.yml logs --since 15m council-gateway
kubectl logs -l app.kubernetes.io/component=council-gateway --since=15m
```

If you previously used the bundled development reader password, replace it
before upgrading. After updating the Secret, recreate the Redis and Sentinel
workloads that provision the ACL and roll Monitor so all three use the new value.

#### Roll back Compose with existing Sentinel volumes

When downgrading to a release before the Monitor reader was added, remove its
discovery grant on **each** Sentinel before switching releases. Connect to each
running Sentinel as its administrator using the deployment's normal TLS settings
and run these commands in the authenticated Redis CLI session.

```text
ACL DELUSER nomos-monitor
SENTINEL FLUSHCONFIG
ACL USERS
```

Check that `ACL USERS` omits `nomos-monitor`. `SENTINEL FLUSHCONFIG` persists
the removal with the current failover state. After the rollback, check the user
list again on all Sentinels. Restarting a Sentinel on the newer release before
downgrading will recreate the grant, so repeat the cleanup if that happens.
Keep the existing volumes so Sentinel has its master and failover state.
[Redis Sentinel command reference](https://redis.io/docs/latest/operate/oss_and_stack/management/sentinel/#sentinel-commands)

### Council Gateway transport

In Compose mTLS mode, the Council Gateway authenticates client certificates and
uses its own certificate to connect to the Council Service's mTLS sidecar.

| Helm deployment | gRPC upstream and generated signup URL | Transport admission |
|---|---|---|
| Gateway enabled, mTLS off (default and Kind) | Gateway Service over HTTP | Agent account bearer |
| mTLS enabled | Council Service over HTTPS | Client certificate and agent account bearer |
| Gateway and mTLS off, dev opt-in | Council Service over HTTP | Agent account bearer |

The Council Service verifies the account bearer and applies tool permissions on
all three paths. When requests go through the Gateway, it verifies the same
bearer before forwarding. With the Gateway disabled and
`networkPolicy.enabled: true`, the chart admits
`ingress-nginx` to the Council Service when an enabled chart ingress host
explicitly targets `service: council`. For an ingress managed outside the
chart or a controller in another namespace, add a NetworkPolicy that allows
that controller to reach the advertised Council listener.

For an mTLS deployment, Agent Signup advertises the direct Council HTTPS URL
by default, even if the Gateway is also running. Set `agentSignup.councilEndpoint`
to a client-reachable HTTPS URL if enrolled clients use an external hostname.
An HTTPS route in front of the Helm Gateway terminates TLS before its HTTP
listener. Strict Helm profiles use the direct Council mTLS listener.

Helm refuses to render gRPC or Agent Signup with both Gateway and mTLS off
unless you explicitly opt in for isolated development:

```yaml
deploymentProfile: dev
councilGateway:
  enabled: false
  allowDirectPlaintextClients: true
```

Monitor uses the Council telemetry stream for completed-review counts, outcomes,
and latency. Each review record can also include the authenticated account ID,
the client category (direct, gRPC, or demo), and the decision's risk, threshold,
and vote counts. The source label comes from the client and does not prove
identity. Older records still count toward throughput and latency.
The Compose reader defaults to the full stream key `nomos:council:telemetry`.
If you customize the Council Service's `redis.key_prefix` or
`telemetry.redis_stream`, set Compose's `MONITOR_STATS_STREAM` to their
concatenation. For example, `redis.key_prefix: "operations:"` and
`telemetry.redis_stream: "council:telemetry"` use
`MONITOR_STATS_STREAM=operations:council:telemetry`.

### Switch the Council Gateway to agent tokens

Every request to `/mcp`, starting with initialization, uses the calling
account's token in the HTTP `Authorization: Bearer` header. The Council
Gateway asks the Council Service to validate the credential before
forwarding the MCP request. The Council Service also checks direct MCP
requests and enforces the selected Council's permissions for each tool.

```mermaid
sequenceDiagram
    participant Client as MCP client
    participant Gateway as Council Gateway
    participant Service as Council Service
    Client->>Gateway: MCP request with the account bearer token
    Gateway->>Service: Private authentication request
    alt Valid credential
        Service-->>Gateway: Account token verified
        Gateway->>Service: Forward the MCP request
        Service-->>Gateway: Tool result or permission error
        Gateway-->>Client: Return response
    else Authentication fails or is unavailable
        Service-->>Gateway: Authentication error
        Gateway-->>Client: Refuse forwarding
    end
```

| Before the cutover | After the cutover |
| --- | --- |
| Shared gateway credential in the HTTP header and an account token in review tool arguments | Account token in the HTTP header from initialization onward |

1. [Provision audit readers](#provision-an-audit-reader) and verify TLS on
   both network hops. For Helm, the Council Gateway's upstream uses HTTPS
   when `mtls.enabled=true`.
2. Update clients to send the account bearer. Use one account store for
   the Council profiles behind the endpoint. The default Council profile's
   store authenticates the token and each tool checks membership and
   permissions for the selected profile.
3. Deploy the Council Gateway, Council Service and updated clients together.
   Existing agent account tokens carry forward. Rollback requires restoring
   the prior deployment and corresponding client configuration together.

| Configuration | Remove when upgrading |
| --- | --- |
| Compose and deployment environment | Shared `MONITOR_MCP_PROXY_TOKEN` and `COUNCIL_MCP_AUTH_MODE` settings |
| Helm overrides | `councilGateway.authMode` and the `monitorMcpProxyToken` secret entries |
| Relay worker connection | `proxy_token` and `auth_token_in_header`. Retain `auth_token` with the existing agent account token. |

The Compose demo, Monitor and Assurance use their own configured accounts for MCP calls.
The demo health check uses the credential-free `/health` route to check Council
Service reachability. Validate account authentication with a separate MCP call.
The demo sends account credentials only over verified HTTPS or a direct local
loopback connection. The mTLS overlay supplies the HTTPS connection for the
Compose demo.
The gRPC bridge accepts the account token in authorization metadata or the
existing gRPC tool argument; it forwards the token as the upstream HTTP
bearer. Relay workers use `connection.auth_token`. See the
[Relay worker example](../integrations/nemo-relay/docs/architecture/01-deployment-and-configuration.md#connect-to-a-council-gateway-that-requires-an-agent-bearer-token).

For shared gRPC deployments, use verified TLS from the client to the bridge
and from the bridge to the Council Gateway. The existing Compose mTLS overlay
configures both hops. The base Compose bridge binds its published port to loopback
and uses HTTP on the private development network. The live gRPC smoke suite uses
TLS for remote targets and accepts configured CA and client credentials via
`COUNCIL_GRPC_CLIENT_TLS_*`. Its health RPC checks connectivity. The
authenticated tool RPCs verify the credential cutover.

Base Compose publishes the Council Gateway on `127.0.0.1`. For direct remote
access, use the mTLS overlay and set `COUNCIL_GATEWAY_TLS_BIND_ADDR` and
`NOMOS_SIGNUP_COUNCIL_ENDPOINT` for the reachable HTTPS listener. The base
Signup endpoint is relative to the machine running the client. See
[remote Compose MCP access](mtls.md#remote-compose-mcp-access).

The Gateway limits aggregate `/mcp` requests per instance before performing an
account lookup. Excess requests receive HTTP 429. The limit applies to both
authenticated and unauthenticated MCP requests. Health routes are outside this
budget. Tune the rate and burst together for the deployed Gateway and account store.

The bundled Docker executor loads its Council verification key at startup.
It prefers the mounted file and falls back to the Council Service's internal
`GET /internal/council-public-key` endpoint. The endpoint and the shared
`COUNCIL_PUBLIC_KEY_EXPORT_PATH` file represent the default Council. The
Council Gateway does not route this endpoint.

For a Council with a different signer, call `council_get_public_key` with
its explicit `council_id`. Verify `public_key_hex` against the provisioned
signer, decode the hex to 32 raw bytes, and mount that key in a separate
read-only file. Set `EXECUTOR_PUBLIC_KEY_PATH` to that file and clear
`EXECUTOR_COUNCIL_URL` to prevent fallback to the default key. Restart the
executor after changing keys and compare the fingerprint logged at startup
with the first 16 hex characters of the file's SHA-256 digest.

For the Assurance, QA ladder, and System One
validators, configure `NOMOS_AUTH_TOKEN` for review and
`NOMOS_LEDGER_READ_TOKEN` for a separate audit-read session. See the
[MCP API reference](reference/mcp-api.md#per-agent-http-authentication).

### Provision an audit reader

Create a dedicated account in the Council Service's account store for each
API-backed reader, a component that fetches audit records through the
Council Service's MCP tools. Grant `ledger:read` and access to the Council
whose records it needs. Browser signup and preset roles do not grant this
permission. Monitor installations that read local ledger files keep using
those files.

```bash
./scripts/agent_accounts.sh create nomos-monitor --council council-prod --permission ledger:read
```

Run the CLI with the deployment's account-store settings and save the issued
token in a secret manager. Set `MONITOR_LEDGER_AGENT_TOKEN` for Monitor when it
calls the Council Service directly. The optional [Assurance reader](assurance/DEPLOYMENT.md)
is a read-only bridge that fetches signed records for the Assurance observer.
Give the bridge its own scoped account and set
`COUNCIL_SOURCE_LEDGER_AGENT_TOKEN` on it. The bridge's upstream Council token
is separate from the `SOURCE_TOKEN` that the observer uses to reach it.
Monitor uses `MONITOR_LEDGER_API_TOKEN` when it calls a bridge configured to
require a bearer credential. In Helm, use the exact environment variable names
as keys in the corresponding Monitor or Assurance Secret.

Provision the account and a verified HTTPS connection before switching an
API-backed reader to this Council Service. An existing plaintext deployment
needs a protected reader-to-Council connection before API audit reads can resume.
Use the [Compose mTLS overlay](mtls.md#development-compose-deployment) or
configure [Helm mTLS](mtls.md#kubernetes-and-private-pki). The Compose overlay
points Monitor and the Assurance reader at `https://council:9443` and
supplies their CA and client certificates.
If Monitor cannot read the ledger, its dashboard reports it as unavailable.
If Redis was unavailable when a Council Service instance initialized, restart
that instance after Redis recovers so it can rebuild its authenticator.

The Assurance live Council validator, QA ladder, and System One validation
use `NOMOS_LEDGER_READ_TOKEN` for ledger reads. Set it to a dedicated scoped
reader credential alongside the existing review credentials in the private
environment or validator environment file. For the live Assurance and QA
ladder runs, prefer the Council Service's direct mTLS endpoint. For example,
a ladder running on the Compose network can set
`LADDER_MCP_URL=https://council:9443/mcp`. Set
`COUNCIL_MCP_TLS_ENABLED=true` and supply the local paths in
`COUNCIL_MCP_TLS_CA_FILE`, `COUNCIL_MCP_TLS_CERT_FILE`, and
`COUNCIL_MCP_TLS_KEY_FILE`. Export these for the QA ladder. The Assurance
validator also accepts them in its private `--env-file`.

If these tools connect through a route or Council Gateway, configure
verified TLS on every hop that forwards the reader credential. For example,
an ingress router that terminates HTTPS must also use TLS to reach the
Gateway, and the Gateway must use TLS to reach the Council Service. The
validator can verify its own HTTPS peer. Deployment configuration protects
the remaining hops.

The System One wrapper invokes its check against `http://127.0.0.1:9901/mcp`
inside the Council pod and supplies its reader token over kubectl's stdin.

### Council gRPC Proxy

Compose service: `council-grpc`

- Publishes `${COUNCIL_GRPC_BIND_ADDR:-127.0.0.1}:${COUNCIL_GRPC_PORT:-9904}:9904`.
- Uses `COUNCIL_MCP_URL=http://council-gateway:8080/mcp`.
- Sends tool calls through the Council Gateway. Completed reviews appear in Monitor's Council Service telemetry.
- Returns `UNAUTHENTICATED` for missing or rejected credentials. An upstream
  transport failure such as an unreachable Council returns `UNAVAILABLE`.

### Agent Signup

Compose service: `agent-signup`

- Publishes `${AGENT_SIGNUP_BIND_ADDR:-0.0.0.0}:${AGENT_SIGNUP_PORT:-9905}:9905`.
- Uses Redis for account storage.
- Uses `NOMOS_ACCOUNT_INTEGRITY_KEY` from
  `COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY`.
- Advertises `NOMOS_SIGNUP_COUNCIL_ENDPOINT`. The base default is
  `http://127.0.0.1:${COUNCIL_GATEWAY_PORT:-9900}/mcp`. For remote deployments, set
  it to the verified HTTPS URL the enrolled client can reach.
- Controlled by `WITH_AGENT_SIGNUP`.

### Demo

Compose service: `demo`

- Controlled by `WITH_DEMO=1`.
- Publishes `${DEMO_PORT:-8000}:8000`.
- Uses `NOMOS_COUNCIL_URL=http://council-gateway:8080/mcp` to check connectivity
  in base Compose. The mTLS overlay sets an HTTPS URL for account-bearing calls.
- Uses `NOMOS_EXECUTOR_URL`, default `http://executor-openshell:9906`.
- Reads `NOMOS_AUTH_TOKEN`, `NOMOS_AGENT_ID`, and optional K8s persona tokens.

### Executors

Default profile: `executor-openshell`

- Starts `openshell` plus `executor-openshell`.
- Publishes `${EXECUTOR_OPENSHELL_PORT:-9907}:9906`.
- Executor container uses `EXECUTOR_REDIS_URL` and, in Sentinel mode,
  `EXECUTOR_REDIS_MODE` plus Sentinel env.
- OpenShell runtime is internal on `openshell:8080`.
- `OPENSHELL_ENDPOINT` defaults to `http://openshell:8080`.
- `OPENSHELL_REQUEST_TIMEOUT` defaults to `30`.

Other profiles:

- `executor-default`: publishes `${EXECUTOR_DEFAULT_PORT:-9902}:9902`.
- `executor-dev`: host-network dev profile on `9903`.

## Helm Values Propagation

Chart root:

- `deploy/kubernetes/nomos/values.yaml`
- `deploy/kubernetes/kind-values.yaml`

Kind uses `kind-values.yaml` layered over chart defaults.

### Global and Images

| Helm value | Effect |
|---|---|
| `global.imagePullPolicy` | Default pull policy for app images. |
| `global.podAnnotations` | Added to pod templates. |
| `global.nodeSelector` | Common node selector. |
| `global.tolerations` | Common tolerations. |
| `global.affinity` | Common affinity. |
| `deploymentProfile` | Becomes `NOMOS_DEPLOY_PROFILE`. |
| `nameOverride` / `fullnameOverride` | Resource naming. |
| `images.*.repository` | Image repository per component. |
| `images.*.tag` | Image tag per component. |
| `images.*.pullPolicy` | Per-image pull policy override. |

### Kubernetes Secrets

The chart can use three secret modes:

1. Helm-managed Secret:
   - `secrets.create=true`
   - values come from `secrets.stringData`.
   - If `KIND_USE_EXISTING_SECRET_ONLY=1` finds that `nomos-secrets` is already
     Helm-owned, it keeps this mode and fills `secrets.stringData` from the live
     Kubernetes Secret through a temporary file.

2. Pre-created Secret:
   - `secrets.create=false`
   - `secrets.existingSecret=nomos-secrets`
   - `KIND_USE_EXISTING_SECRET_ONLY=1` selects this mode for local Kind and
     validates the Secret before Helm runs when the Secret is not Helm-owned.

3. External Secrets:
   - `externalSecrets.enabled=true`
   - External Secrets Operator writes the same Kubernetes Secret contract.

`secrets.keys` maps logical fields to Kubernetes Secret key names. Pods refer to
those keys through `secretKeyRef`, so the pod specs do not care whether the
source is Helm stringData, a pre-created Secret, or Vault/ESO.

Redis telemetry is the Helm default. Before upgrading a deployment that used
the shipped dashboard password, replace it in `secrets.stringData.monitorDashboardPassword`
in your private Helm values file, or update `MONITOR_DASHBOARD_PASSWORD` in the
Secret's source. Restart Monitor after the Secret changes so the pod reads the
new value.

Important secret keys:

| Logical value | Default Secret key |
|---|---|
| Redis password | `REDIS_PASSWORD` |
| Monitor Redis reader password | `MONITOR_REDIS_PASSWORD` |
| NVIDIA API key | `NVIDIA_API_KEY` |
| Anthropic API key | `ANTHROPIC_API_KEY` |
| OpenAI API key | `OPENAI_API_KEY` |
| Account integrity key | `COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY` |
| Council management token | `COUNCIL_MANAGEMENT_TOKEN` |
| Monitor internal token | `MONITOR_INTERNAL_TOKEN` |
| Monitor dashboard user | `MONITOR_DASHBOARD_USER` |
| Monitor dashboard password | `MONITOR_DASHBOARD_PASSWORD` |
| Signup admin user | `NOMOS_SIGNUP_ADMIN_USER` |
| Signup admin password | `NOMOS_SIGNUP_ADMIN_PASSWORD` |
| Demo Basic auth password | `DEMO_AUTH_PASSWORD` |
| Demo token | `NOMOS_AUTH_TOKEN` |
| Demo agent ID | `NOMOS_AGENT_ID` |
| Demo K8s admin token | `NOMOS_AUTH_TOKEN_K8S_ADMIN` |
| Demo K8s dev token | `NOMOS_AUTH_TOKEN_K8S_DEV` |
| Demo K8s readonly token | `NOMOS_AUTH_TOKEN_K8S_READONLY` |

### Redis Helm Values

| Helm value | Default | Effect |
|---|---:|---|
| `redis.enabled` | `true` | Render bundled Redis resources. |
| `redis.topology.mode` | `sentinel` | `sentinel` or `standalone`. |
| `redis.replicas` | `3` | Redis StatefulSet replicas in Sentinel mode. |
| `redis.service.port` | `6379` | Redis service/container port. |
| `redis.sentinel.masterName` | `nomos-master` | Sentinel master name. |
| `redis.sentinel.quorum` | `2` | Sentinel quorum. |
| `redis.sentinel.replicas` | `3` | Sentinel Deployment replicas. |
| `redis.sentinel.service.port` | `26379` | Sentinel service/container port. |
| `redis.sentinel.downAfterMilliseconds` | `5000` | Sentinel down-after setting. |
| `redis.sentinel.failoverTimeoutMilliseconds` | `30000` | Sentinel failover timeout. |
| `redis.sentinel.parallelSyncs` | `1` | Sentinel parallel syncs. |
| `redis.config.maxmemory` | `192mb` | Redis memory cap. |
| `redis.config.maxmemoryPolicy` | `noeviction` | Redis eviction policy. |
| `redis.persistence.enabled` | `true` | PVC-backed data. |
| `redis.persistence.size` | `1Gi` | Redis PVC size. |
| `redis.persistence.appendfsync` | `everysec` | AOF fsync policy. |
| `redis.persistence.save` | configured list | RDB save points. |
| `redis.podDisruptionBudget.enabled` | `true` | Render PDB. |
| `redis.resources` | requests/limits | Redis resource requests/limits. |

Computed helpers:

- `nomos.redisMode` validates `standalone` or `sentinel`.
- `nomos.redisSentinelNodes` renders `<release>-redis-sentinel:<port>`.

Pods receive:

- Council: `COUNCIL_REDIS_MODE`, `COUNCIL_REDIS_SENTINEL_SERVICE_NAME`,
  `COUNCIL_REDIS_SENTINEL_NODES`.
- Signup: `NOMOS_SIGNUP_REDIS_MODE`,
  `NOMOS_SIGNUP_REDIS_SENTINEL_SERVICE_NAME`,
  `NOMOS_SIGNUP_REDIS_SENTINEL_NODES`.
- Executor: `EXECUTOR_REDIS_MODE`,
  `EXECUTOR_REDIS_SENTINEL_SERVICE_NAME`,
  `EXECUTOR_REDIS_SENTINEL_NODES`.

### OPA Helm Values

| Helm value | Default | Effect |
|---|---:|---|
| `opa.enabled` | `true` | Render bundled OPA. |
| `opa.logLevel` | `info` | OPA log level. |
| `opa.service.port` | `8181` | OPA service port. |
| `opa.resources` | requests 25m / 64Mi, limits 250m / 256Mi | OPA resources. |

Council OPA values:

| Helm value | Default | Env var |
|---|---:|---|
| `council.opa.enabled` | `true` | `COUNCIL_OPA_ENABLED` with `opa.enabled`. |
| `council.opa.decisionPath` | `/v1/data/nomos/intent/decision` | `COUNCIL_OPA_DECISION_PATH` |
| `council.opa.policyId` | `strict-shell` | `COUNCIL_OPA_POLICY_ID` |
| `council.opa.gitWorkflowPolicyId` | `git-workflow-local` | `GIT_WORKFLOW_COUNCIL_OPA_POLICY_ID` |
| `council.opa.timeoutMs` | `500` | `COUNCIL_OPA_TIMEOUT_MS` |
| `council.opa.failClosed` | `true` | `COUNCIL_OPA_FAIL_CLOSED` |

### Council Helm Values

| Helm value | Default | Effect |
|---|---:|---|
| `council.replicas` | `1` | Council Deployment replicas. |
| `council.service.port` | `9901` | Internal council service port. |
| `council.telemetry.enabled` | `true` | `COUNCIL_TELEMETRY_ENABLED`. |
| `council.telemetry.timeoutMs` | `250` | `COUNCIL_TELEMETRY_TIMEOUT_MS`. |
| `council.allowUncertifiedEvidence` | `true` | `COUNCIL_ALLOW_UNCERTIFIED_EVIDENCE`. |
| `council.allowPublicBind` | `false` | `NOMOS_ALPHA_ALLOW_PUBLIC_BIND`. |
| `council.workflowMaxConcurrency` | empty (worker default `8`) | `COUNCIL_WORKFLOW_MAX_CONCURRENCY`. |
| `council.persistence.keys.*` | enabled, `256Mi` | Council private key PVC. |
| `council.persistence.publicKeys.*` | enabled, `64Mi` | Public key PVC shared with executor. |
| `council.persistence.ledger.*` | enabled, `1Gi` | Ledger PVC. |
| `council.persistence.dynamicConfig.*` | enabled, `256Mi` | Dynamic council config PVC. |
| `council.resources` | requests 100m / 256Mi, limits 1 / 1Gi | Resource requests/limits. |

### Council Gateway, Monitor, gRPC, Signup, Demo

| Helm value | Default | Effect |
|---|---:|---|
| `councilGateway.enabled` | `true` | Render the Council Gateway. Set to `false` for strict mTLS profiles. |
| `councilGateway.allowDirectPlaintextClients` | `false` | Opt in to direct plaintext gRPC upstream and signup URLs when the Gateway and mTLS are off in an isolated `dev` deployment. |
| `councilGateway.maxRequestBodySize` | `"1m"` | MCP request body limit at the Helm Gateway. |
| `councilGateway.authRequestsPerSecond` | `200` | Aggregate MCP requests per second admitted to authentication, per Gateway pod. |
| `councilGateway.authBurst` | `400` | Additional requests admitted in a burst, per Gateway pod. |
| `monitor.enabled` | `true` | Render monitor. |
| `monitor.service.port` | `9901` | Monitor service port. |
| `councilGrpc.enabled` | `true` | Render gRPC proxy. |
| `councilGrpc.service.port` | `9904` | gRPC service port. |
| `agentSignup.enabled` | `true` | Render signup UI/API. |
| `agentSignup.service.port` | `9905` | Signup service port. |
| `agentSignup.councilEndpoint` | generated in-cluster MCP URL | Advertises the Council HTTPS listener when mTLS is enabled. Otherwise, uses the Gateway when enabled and the Council Service for explicitly allowed plaintext development. Set an explicit client-reachable URL for external clients. mTLS requires HTTPS. |
| `agentSignup.allowedCouncils` | `council-prod` | Signup allowed councils. |
| `agentSignup.defaultRole` | `developer` | Signup default role. |
| `agentSignup.allowedRoles` | `readonly,developer` | Signup allowed roles. |
| `demo.enabled` | `false` | Gates the demo NetworkPolicies only. The chart ships no demo Deployment or Service, so this renders no workload — the demo UI is Compose-only. |
| `demo.service.port` | `8000` | Demo port referenced by the NetworkPolicies. |
| `demo.auth.user/password` | empty | Direct demo HTTP Basic auth values; otherwise Secret refs are used. |
| `demo.auth token fields` | empty | Direct demo agent token values; otherwise Secret refs are used. |

### Executor and OpenShell Helm Values

| Helm value | Default | Effect |
|---|---:|---|
| `executorOpenshell.enabled` | `true` | Render OpenShell executor adapter. |
| `executorOpenshell.replicas` | `1` | Executor replicas. |
| `executorOpenshell.service.port` | `9907` | Service port. |
| `executorOpenshell.service.targetPort` | `9906` | Container port. |
| `executorOpenshell.redisKeyPrefix` | `nomos` | Redis prefix env as `nomos:`. |
| `executorOpenshell.requestTimeout` | `30` | OpenShell request timeout. |
| `executorOpenshell.persistence.keys.*` | enabled, `256Mi` | Executor key PVC. |
| `executorOpenshell.persistence.workspace.*` | enabled, `2Gi` | Workspace PVC. |
| `openshell.enabled` | `true` | Render OpenShell runtime. |
| `openshell.service.port` | `8080` | Internal OpenShell service port. |
| `openshell.allowedWorkdirs` | `/workspace` | Runtime allowed workdirs. |
| `networkPolicy.enabled` | `false` | Render/enforce NetworkPolicies when CNI supports them. |

## Application Config Flow

The council MCP server (`python -m nomos.mcp_server` / `nomos-mcp-server`) loads
the `--config` (or `--config-file`) CLI path when supplied, and otherwise falls
back to:

```text
${COUNCIL_CATALOG_PATH:-configs/local_council_catalog.yaml}
```

Compose sets:

```text
COUNCIL_CATALOG_PATH=/app/dynamic-config/local_council_catalog.yaml
```

The deploy script seeds `deploy/dynamic-config/` with:

- `local_council_catalog.yaml`
- `council.yaml`
- `git_workflow_council.yaml` when present
- `councils/` for dynamic profiles

The catalog maps council IDs to config files:

```yaml
default_council_id: council-prod
councils:
  council-prod:
    config_file: council.yaml
```

The referenced file is a single-council file, not another catalog. Keys next
to `config_file` override it: mappings merge and lists are replaced. To change
some inherited members without restating the `members` list, use
`member_overrides`. Each entry names an inherited member by `id` and is merged
into it, so its own lists (such as `priorities`) are still replaced. Member
order is kept. An unknown `id`, an `id` repeated in the overrides, or an `id`
that appears twice in the inherited file is an error. The catalog store applies
the same rules before it saves a profile. See
[`configs/use-cases/chat-agent/council.yaml`](../configs/use-cases/chat-agent/council.yaml).

`configs/council.yaml` contains runtime placeholders such as:

```yaml
redis:
  mode: "${COUNCIL_REDIS_MODE:-standalone}"
  host: "${COUNCIL_REDIS_HOST}"
  port: "${COUNCIL_REDIS_PORT:-6379}"
  password: "${COUNCIL_REDIS_PASSWORD}"
  sentinel_service_name: "${COUNCIL_REDIS_SENTINEL_SERVICE_NAME:-}"
  sentinel_nodes: "${COUNCIL_REDIS_SENTINEL_NODES:-}"
```

Those placeholders are resolved by `CouncilSettings` and `RedisConfig` inside
the container. In Sentinel mode, validation requires both a master name and
sentinel nodes.

### Validate Council YAML before upgrading

Nomos rejects duplicate keys within the same YAML mapping in the Council
configuration, including the multi-Council index and its referenced profiles.
This applies even when screening is disabled. A duplicate in one profile can
prevent the entire catalog from loading.

Before upgrading, run the validator from the target release against the index
and profile files the deployment will use. Keep their relative paths and
validate with the deployment's configuration environment.

```bash
uv run scripts/councils.py --catalog /path/to/local_council_catalog.yaml validate
```

If validation reports a duplicate key, use the reported file and line to find
it. Confirm the intended value and write the key once. Older releases kept
the last value when the same key appeared twice. For example, if a profile
contains `enabled: false` and then `enabled: true` in the same mapping, keep
only `enabled: true` if you intend to preserve the previous behavior. Run
validation again after correcting the files. Settings inherited or overridden
through the catalog still follow the usual precedence.

### Changing the Council Model Configuration

For a step-by-step self-hosted endpoint setup, see
[Deploy Nomos with Self-Hosted Models](self-hosted-models.md).

`configs/council.yaml` and the Helm-packaged copy at
`deploy/kubernetes/nomos/files/council/council.yaml` are release templates, kept
identical by `test_shipped_council_templates_match`. Editing a template does not
change a council that is already running: the first bootstrap copies the
template to a live location and later runs leave that copy alone, so operator
edits survive a redeploy.

| Deployment | Live council profile |
|---|---|
| Compose | `deploy/dynamic-config/council.yaml` on the host |
| Helm `storage.mode=pvc` | `/app/dynamic-config/council.yaml` on the `-dynamic-config` claim |
| Helm `storage.mode=service` (the Kind default) | `/bootstrap-config`, mounted read-only from the packaged ConfigMap |

In Compose, edit the host file, put any new provider key in `deploy/.env`, then
recreate the `council` service, which reads provider keys from its environment
only at startup. In Helm PVC mode, edit the profile in the council pod; the
runtime reloads changed catalog and profile files on the next request. In
service mode the catalog is read-only. Supply a complete profile with
`--set-file council.configOverride=/absolute/path.yaml` on `helm upgrade`, or
update the packaged files under `deploy/kubernetes/nomos/files/council/`.
The chart rolls out the council when its ConfigMap profile changes. The Kind
bootstrappers accept `KIND_COUNCIL_PROFILE_FILE` and pass it to Helm; the
[self-hosted launcher](self-hosted-models.md) generates that file for you.

Copy the live profile before editing it so you can restore it.
`COUNCIL_CONFIG_FILE` is a separate static mount at `/app/configs/council.yaml`;
it does not replace the live dynamic profile. When running management commands
from a checkout, pass `--catalog` pointing at a writable copy of the catalog
and its profiles so the command does not edit the release templates.

After a model change, run the
[endpoint compatibility and deployed MCP checks](council-mcp-validation.md)
against the intended council and confirm which model it actually requested. A
passing health check does not prove routing.

## Council Capacity Settings

Two settings decide how many reviews a council replica works on at once, and
they are sized together:

- `COUNCIL_WORKFLOW_MAX_CONCURRENCY` (Compose: `deploy/.env`; Helm:
  `council.workflowMaxConcurrency`) is the number of requests the MCP worker
  runs at once per council tool. Further requests wait. Unset or empty keeps
  the worker's default of `8`; `0` removes the cap.
- `llm_backends.<name>.max_concurrent` in the council profile (default `4`)
  bounds the model calls in flight to that backend's endpoint, per replica. One
  review makes several model calls (members, chairman and, when enabled, code
  review), so raising the first setting without the second only moves the
  queue.

`max_pending_intents` (default `1000`) remains the bound on reviews a replica
admits.

The council profile also accepts the limits below. They are YAML keys with no
environment override; set them in the live profile as described in
[changing the council model configuration](#changing-the-council-model-configuration).
The shipped defaults suit the default sizing; revisit them when you raise the
two settings above.

| Profile key | Default | Effect |
|---|---:|---|
| `signing.writ_workers` | `4` | Writ signatures in progress at once. |
| `signing.writ_capacity` | `64` | Writ signatures in progress plus waiting. Beyond it `authorize` returns a retryable error and issues no writ. |
| `opa.max_connections` | `32` | OPA requests in flight, and pooled connections. |
| `opa.max_queued_requests` | `64` | OPA requests allowed to wait for a connection. Beyond it the check fails, which denies the request when `opa.fail_closed` is true. |
| `opa.admission_timeout_ms` | `500` | Longest wait for an OPA connection before the check fails. |
| `opa.connect_timeout_ms` | `opa.timeout_ms` | Connect deadline, separate from the per-phase `opa.timeout_ms`. One policy request, start to finish, is bounded by the sum of the two; past it the check fails. |
| `opa.keepalive_expiry_seconds` | `5` | Idle time after which a pooled OPA connection is closed. |
| `telemetry.http_concurrency`, `telemetry.http_capacity` | `4`, `64` | Monitor telemetry posts in flight, and in flight plus waiting. Records beyond the capacity are dropped. |
| `telemetry.redis_concurrency`, `telemetry.redis_capacity` | `4`, `64` | The same for the Redis telemetry stream. |
| `max_retained_workflows`, `workflow_retention_seconds`, `workflow_cleanup_batch`, `workflow_durable_cleanup_enabled` | | See [workflow state retention](workflow-state-retention.md). |

In service mode the council applies its PostgreSQL migrations at startup. Two
of them build an index with `CREATE INDEX CONCURRENTLY`, which does not block
reads or writes of the table but takes time proportional to its size; replicas
that start meanwhile wait for the one that is migrating.

Two diagnostics are read from the council container's environment and are off
by default. Neither the Compose file nor the chart passes them through; set
them on the council container for the duration of an investigation.

| Variable | Effect |
|---|---|
| `COUNCIL_LOOP_LAG_MONITOR=1` | Log event-loop lag every 10 seconds. |
| `NOMOS_DELIVERY_TRACE=1` | Record response-delivery metadata to a local file. See [delivery tracing](delivery-tracing.md). |

## Account Creation Flow

By default, `deploy_stack.sh` creates or verifies one agent account.

Compose path:

1. Starts Redis topology.
2. Runs a one-off `council` container with inline Python.
3. Writes account data to Redis.
4. Stores `NOMOS_AGENT_ID` and `NOMOS_AUTH_TOKEN` in `deploy/.env` when a new
   token is minted.

Kind path:

1. Deploys Helm.
2. Execs into the council pod.
3. Runs `scripts/agent_accounts.py`.
4. Stores `NOMOS_AGENT_ID` and `NOMOS_AUTH_TOKEN` in `deploy/.env`.
5. Patches the Kubernetes Secret with the token.
6. Attempts a `rollout restart` of `<release>-demo` so it would pick up the
   token. The chart renders no demo Deployment, so this is a tolerated no-op on
   a stock Kind deploy.

Skip with:

```bash
SKIP_ACCOUNT=1 ./scripts/deploy_stack.sh
```

Rotate with:

```bash
AGENT_FORCE_ROTATE=1 ./scripts/deploy_stack.sh
```

Manage accounts on a Docker-only host:

```bash
./scripts/agent_accounts.sh create alice-agent --role developer
./scripts/agent_accounts.sh rotate-token alice-agent
./scripts/agent_accounts.sh grant-council alice-agent council-prod
./scripts/agent_accounts.sh list
```

The account helper uses the same Compose Redis topology selection as the main
deploy script. It defaults to Sentinel and can read `COMPOSE_REDIS_TOPOLOGY`
from `deploy/.env`.

## Public Endpoints

Compose publishes these by default when the relevant service is enabled:

| Endpoint | Default URL | Gate |
|---|---|---|
| Monitor UI | `http://$NOMOS_PUBLIC_HOST:9901/` | Always in Compose deploy. |
| MCP | `http://127.0.0.1:9900/mcp` | Council Gateway. Use the [account bearer](#switch-the-council-gateway-to-agent-tokens). |
| gRPC | `127.0.0.1:9904` | Always in Compose deploy. |
| Agent signup | `https://$NOMOS_PUBLIC_HOST:9905/` | `WITH_AGENT_SIGNUP=1` default. |
| Agent admin | `https://$NOMOS_PUBLIC_HOST:9905/admin` | `WITH_AGENT_SIGNUP=1` default. |
| OpenShell executor | `http://$NOMOS_PUBLIC_HOST:9907` | `EXECUTOR_PROFILE=executor-openshell`. |
| Demo UI | `https://$NOMOS_PUBLIC_HOST:8000` | `WITH_DEMO=1`. |
| Redis | `$NOMOS_PUBLIC_HOST:6379` | Always published by base Compose. |
| OPA | `http://$NOMOS_PUBLIC_HOST:8181` | `WITH_OPA=1` default. |

The standard Kind bootstrap forwards Council MCP and Monitor separately. If the
Gateway Service is disabled, bootstrap forwards the Council Service's named `mcp`
port instead. For a direct mTLS listener, use the printed HTTPS hostname and the
deployment CA and client certificate. If bootstrap has no client certificate for
its local check, it verifies the TCP forward and prints the authenticated probe
command for the operator. The ingress bootstrap also supports the
[Kind Gateway hostname](../deploy/kubernetes/README.md#access).

| Port-forward | Default local URL | Gate |
|---|---|---|
| Council MCP | `http://127.0.0.1:9900/mcp` or the printed direct mTLS URL | `KIND_PORT_FORWARD_GATEWAY=1`. |
| Monitor dashboard | `http://127.0.0.1:9901` | `KIND_PORT_FORWARD_MONITOR=1`. |
| Council gRPC | `127.0.0.1:9904` | `KIND_PORT_FORWARD_GRPC=1`. |
| Signup | `https://127.0.0.1:9905` | `KIND_PORT_FORWARD_AGENT_SIGNUP=1`. |
| Demo | n/a | The chart has no demo workload to forward to; the demo is Compose-only. |
| Executor | `http://127.0.0.1:9907` | `KIND_PORT_FORWARD_EXECUTOR=1`. |

## Persistent State

Compose volumes:

- `redis-data`, `redis-data-1`, `redis-data-2`
- `council-keys`
- `council-public-keys`
- `council-ledger`
- executor key/workspace volumes

Host bind mounts:

- `deploy/dynamic-config` -> dynamic council catalog/profiles.
- `deploy/executor*.yaml` -> executor configs.
- `policies` -> OPA policies.

Helm PVCs:

- Redis persistence.
- Council private keys.
- Council public keys.
- Council ledger.
- Council dynamic config.
- Executor keys.
- Executor workspace.

## Common Recipes

Local Compose with Sentinel, OpenShell, signup, and the demo UI:

```bash
DEPLOY_TARGET=compose WITH_DEMO=1 EXECUTOR_PROFILE=executor-openshell ./scripts/deploy_stack.sh
```

For authenticated demo calls or remote MCP access, use the
[Compose mTLS recipe](mtls.md#development-compose-deployment).

Remote Compose with external OPA:

```bash
DEPLOY_TARGET=compose WITH_OPA=0 COUNCIL_OPA_URL=https://opa.example.internal ./scripts/deploy_stack.sh
```

Remote Compose with no signup UI:

```bash
DEPLOY_TARGET=compose WITH_AGENT_SIGNUP=0 ./scripts/deploy_stack.sh
```

Remote Compose with standalone Redis:

```bash
DEPLOY_TARGET=compose COMPOSE_REDIS_TOPOLOGY=standalone ./scripts/deploy_stack.sh
```

Kind with defaults:

```bash
NVIDIA_API_KEY=nvapi-... ./scripts/deploy_stack.sh
```

Kind with an existing Kubernetes Secret and no local env writes:

```bash
KIND_USE_EXISTING_SECRET_ONLY=1 ./scripts/deploy_stack.sh
```

Kind without local port-forwards:

```bash
KIND_PORT_FORWARD=0 ./scripts/deploy_stack.sh
```

Kind reusing images:

```bash
SKIP_BUILD=1 ./scripts/deploy_stack.sh
```

## Troubleshooting Checklist

### Demo endpoint is missing

Compose:

```bash
DEPLOY_TARGET=compose WITH_DEMO=1 ./scripts/deploy_stack.sh
```

Then look for:

```text
Demo UI: https://<host>:8000
```

Kind:

- Not available. The chart ships no demo Deployment or Service, so there is
  nothing to enable or port-forward. Use the Compose path above.

### Sentinel validation fails with missing `sentinel_nodes`

Check that the Sentinel override is active:

```bash
docker compose -f deploy/docker-compose.yml \
  -f deploy/docker-compose.redis-sentinel.yml \
  --profile executor-openshell config --services
```

Expected services include:

```text
redis-1
redis-2
redis-sentinel-1
redis-sentinel-2
redis-sentinel-3
```

Also check the council container has:

```text
COUNCIL_REDIS_MODE=sentinel
COUNCIL_REDIS_SENTINEL_SERVICE_NAME=nomos-master
COUNCIL_REDIS_SENTINEL_NODES=redis-sentinel-1:26379,redis-sentinel-2:26379,redis-sentinel-3:26379
```

### Wrong public URL is printed

Set:

```bash
NOMOS_PUBLIC_HOST=<reachable-ip-or-dns>
```

The deploy script writes it to `deploy/.env` and uses it for applicable service
URLs. The base MCP and gRPC endpoints use loopback. Use the
[remote MCP settings](mtls.md#remote-compose-mcp-access) for a shared endpoint.

### Port conflict

Override the relevant port in the shell or `deploy/.env`:

```bash
MONITOR_PORT=19901 DEPLOY_TARGET=compose ./scripts/deploy_stack.sh
```

The script preflights common host ports before starting services.

### Account token did not change

Existing accounts are not rotated unless requested:

```bash
AGENT_FORCE_ROTATE=1 ./scripts/deploy_stack.sh
```

### Compose did not pick up a topology change

Force recreation of Redis topology services:

```bash
docker compose -f deploy/docker-compose.yml \
  -f deploy/docker-compose.redis-sentinel.yml \
  --profile executor-openshell \
  up -d --force-recreate redis redis-1 redis-2 redis-sentinel-1 redis-sentinel-2 redis-sentinel-3
```

Do not use `down -v` unless you intentionally want to delete volumes.
