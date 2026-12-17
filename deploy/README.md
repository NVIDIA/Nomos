<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Nomos local dev deployments

For application-level mutual TLS, certificate requirements, the Compose
overlay, and Helm Secret wiring, see [Mutual TLS configuration](../docs/mtls.md).

`scripts/deploy_stack.sh` supports the `dev` deployment profile for both Kind
and Compose. It rejects `alpha`, `prod`, and `production` before startup because
these local defaults lack the complete mTLS configuration and TLS-enabled
PostgreSQL and Vault backends required by strict profiles. For those profiles,
configure deployments directly using [the mTLS guide](../docs/mtls.md).

Two local paths bring up a **service-mode** Nomos stack (PostgreSQL durable store +
Vault transit signing + redis sentinel + nginx `/mcp` gateway + monitor + executor /
OpenShell + agent-signup + OPA), at functional parity:

| Path | Orchestrator | One command | Vault auth |
|------|--------------|-------------|------------|
| **docker-compose** | Docker | `deploy/scripts/compose-up.sh` | AppRole |
| **Kind** | Kubernetes (kind) | `deploy/kubernetes/scripts/kind-up.sh` | kubernetes-auth |

This page covers **docker-compose**. For Kind, see [`kubernetes/README.md`](kubernetes/README.md).

## Prerequisites

- **Docker Engine** running, plus the **`docker compose` v2** plugin (`docker compose version`).
- An `NVIDIA_API_KEY` for the default models routed through NVIDIA API Catalog
  NIM inference endpoints. Choose **Generate API Key** for a model on
  [build.nvidia.com](https://build.nvidia.com/) and put it in `deploy/.env`, or
  let the first run prompt for it. These hosted endpoints are intended for
  evaluation and trial use. For production deployments, use a self-hosted
  NVIDIA NIM endpoint or another production-suitable inference backend, such
  as the documented direct-provider alternatives. Review the
  [NVIDIA API Trial Terms](https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf)
  before relying on the hosted API Catalog endpoints.

Nothing else to set up — every other secret is generated for you.

## Quick start

One command brings up **and verifies** the whole service-mode stack:

```bash
deploy/scripts/compose-up.sh
```

On the first run it prompts for the LLM key, then builds the images (a few minutes). Re-runs are
idempotent and reuse `deploy/.env`. Add `-y` to skip all prompts (the LLM key must already be in
`deploy/.env`). When it finishes you'll see `VERIFY PASSED` and a summary of URLs + credentials.

`compose-up.sh` runs, in order:

1. **Preflight** — checks `docker` + the `docker compose` v2 plugin.
2. **LLM key (required)** — prompts for `NVIDIA_API_KEY`; the council
   validates these NIM backends at boot. Stored in `deploy/.env`.
3. **Dev secrets** — auto-generates and persists every secret (redis password, account
   integrity key, dashboard/signup passwords, Postgres password, and Vault dev root token) to the gitignored `deploy/.env` (`0600`). Idempotent: existing values are
   reused. `--regenerate-secrets` rotates them.
4. **Backends** — starts `postgres` + `vault`, then **bootstraps Vault** (transit engine,
   `nomos-council` / `nomos-executor` ed25519 keys, an `nomos-signer` AppRole) and writes the
   resulting `VAULT_ROLE_ID` / `VAULT_SECRET_ID` back to `deploy/.env`.
5. **Stack** — builds + brings up the rest in service mode (the council self-migrates the
   Postgres schema at startup).
6. **Register + verify** — registers a demo agent into Postgres and runs `compose-verify.sh`
   end-to-end (authorize → writ → execute → **signed evidence** via Vault transit).

On success it prints the published URLs + credentials (also in `deploy/.env`):

| Service | URL | Auth |
|---------|-----|------|
| council `/mcp` (gateway) | `http://localhost:9900/mcp` | `Authorization: Bearer <NOMOS_AUTH_TOKEN>` |
| monitor dashboard | `http://localhost:9901/` | `MONITOR_DASHBOARD_USER` / `…_PASSWORD` |
| agent-signup console | `https://localhost:9905/` | `NOMOS_SIGNUP_ADMIN_USER` / `…_PASSWORD` |
| demo UI | `https://localhost:8000/` | `DEMO_AUTH_USER` / `DEMO_AUTH_PASSWORD` |

Base Compose keeps the Council Gateway on loopback. For authenticated demo
actions or direct remote MCP access, use the [Compose mTLS overlay](../docs/mtls.md#development-compose-deployment).

## Other commands

```bash
deploy/scripts/compose-verify.sh                       # re-run the full verification
deploy/scripts/compose-register-agent.sh <id> [council]  # mint another agent (AGENT_ROLE=readonly|developer|operator)
deploy/scripts/compose-down.sh                         # tear down + clear volumes (Postgres + Vault reset together)
deploy/scripts/compose-down.sh --keep-volumes          # stop without clearing volumes
```

## Using other model backends

For a ready-to-run local NIM with pure local or mixed local/API Catalog
routing, run `deploy/scripts/self-hosted-up.sh --target compose --mode pure`
or `--mode mixed`. See the [self-hosted models guide](../docs/self-hosted-models.md)
for hardware, credentials, and role selection. The same guide covers an
existing self-hosted endpoint.

The active Compose service-mode profile is `deploy/dynamic-config/council.yaml`.
The bootstrap restricts this directory to its owner and `COUNCIL_CONFIG_GID`,
which is saved in `deploy/.env` and added to the council container's groups.
It defaults to the deploying user's primary group. On shared hosts, set it to
a dedicated Nomos group your account belongs to; all members can edit council
configuration. Newly created entries inherit the group through setgid directories.

That file includes a commented mixed-model example (different NVIDIA API Catalog
models per voting member) and a commented direct-vendor example (Anthropic or
OpenAI). To activate either example:

1. Update backend definitions and every member, chairman, and code-review
   reference in the live profile.
2. Put the matching provider key in `deploy/.env`. API Catalog backends continue
   to use `NVIDIA_API_KEY`. For direct vendors, see
   [Anthropic authentication](https://platform.claude.com/docs/en/manage-claude/authentication)
   or the [OpenAI quickstart](https://developers.openai.com/api/docs/quickstart).
3. Set `ALLOW_MISSING_NVIDIA_API_KEY=1` if the profile no longer uses NVIDIA inference.
4. Recreate the council so it picks up the new profile and environment.

For how the live profile relates to the shipped template, and the equivalent
steps for Kind, see
[changing the council model configuration](../docs/deployment-setup.md#changing-the-council-model-configuration).

## How it is wired

- **Layered compose files** — `docker-compose.yml` (base) + `docker-compose.redis-sentinel.yml`
  (3 redis nodes + 3 sentinels) + `docker-compose.service.yml` (this overlay: adds `postgres`,
  `vault`, `council-gateway`, and flips council/executor/monitor/agent-signup to service mode).
  The `dc()` helper in `scripts/dev-lib.sh` composes the base plus the redis topology
  overlay, and adds any file named in `COMPOSE_EXTRA_FILES` (which is how the service
  overlay is applied), with the `executor-openshell` profile.
- **Vault (AppRole)** — compose has no Kubernetes API, so the council/executor authenticate to
  Vault with `VAULT_ROLE_ID` / `VAULT_SECRET_ID` (the only non-k8s auth the app supports). The
  dev Vault is `server -dev` (in-memory) — its keys are **ephemeral**, so `compose-down.sh`
  clears the Postgres volume too, keeping the pair consistent.
- **Gateway** — `council-gateway` verifies account bearers with the Council Service
  before forwarding `/mcp`. An invalid or missing bearer receives HTTP 401.
  The Gateway returns HTTP 429 when its aggregate authentication budget is exceeded.
  Monitor serves the dashboard and reads the ledger through the Council API
  (`MONITOR_LEDGER_SOURCE=api`).
- **Ledger genesis upgrade** — run the migration runner as the schema owner to apply
  `0006_ledger_genesis_guard.sql`, including on installations that already applied `0005`.
  It requires a SQL `NULL` previous hash for a new genesis and preserves the existing
  next-entry and head rules. Repeating the migration runner is safe. Historical rows
  are left untouched: an already malformed genesis remains invalid and must be
  investigated separately; this migration does not repair or certify stored chains.
- **Ledger head consistency upgrade** — migration `0007_ledger_head_consistency.sql`
  binds trigger lookups to the ledger schema, copies the hash from the stored entry
  for a pre-existing head sequence, and requires entry insertion and head advancement
  in the same transaction. It does not change historical entries or certify the chain.
- **Ledger is append-only at the database** — migration `0005_ledger_append_only.sql` installs
  triggers that reject any `UPDATE`/`DELETE` on `ledger_entries` and any `ledger_chains` head
  change other than advancing by exactly one to a hash that exists. Triggers bind every role
  except one that can `ALTER` the tables, so a real deployment splits roles: run migrations as
  the owner (`COUNCIL_DATABASE_MIGRATION_URL`, or `python -m nomos.store.migrate` from a job
  using the same `NOMOS_DEPLOY_PROFILE` and PostgreSQL TLS settings as Council) and
  give the service (`COUNCIL_DATABASE_URL`) a runtime role with no DDL, no `TRUNCATE`, and only
  `SELECT, INSERT` on `ledger_entries` / `SELECT, INSERT, UPDATE` on `ledger_chains` (the
  service inserts the chain row at first boot; plus the other tables' normal DML). The local compose keeps one dev role; it exercises the triggers but does
  not prove the split. In-process startup compares the two connections before migration.
  They must reach the same database and resolve the same schema and Nomos relations.
  Sketch for the runtime role:

  ```sql
  CREATE ROLE nomos_rt LOGIN PASSWORD '...';
  GRANT USAGE ON SCHEMA public TO nomos_rt;
  GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nomos_rt;
  REVOKE UPDATE, DELETE, TRUNCATE ON ledger_entries FROM nomos_rt;
  REVOKE DELETE, TRUNCATE ON ledger_chains FROM nomos_rt;
  ```
- **Monitor signature verification** — `MONITOR_LEDGER_PUBLIC_KEYS` lists every council public
  key the dashboard trusts (key-file paths or `hex:<64>`, comma-separated). An entry whose
  signature fails against those keys is shown as broken, so after a Vault transit key
  rotation keep the previous versions' public keys in the list alongside the current one;
  otherwise every entry signed before the rotation reads as tampered. If the variable is set
  but none of its entries loads, ledger reads return HTTP 503. Monitor retries key loading on
  the next ledger read. Dashboard metrics remain available while Council exports the key.
  For Helm, set `monitor.ledgerPublicKeys` in your values file to a list of
  quoted `hex:` strings, each followed by 64 hexadecimal digits. Both the Kind
  API deployment and the file-backed deployment pass the list to Monitor as
  `MONITOR_LEDGER_PUBLIC_KEYS`. The default empty list keeps hash and link checks only.
  Vault-backed Compose service mode defaults to
  hash and link checks until keys are provisioned. Local-signer Compose defaults to its
  exported key file. An explicit empty value selects hash and link checks in either mode.
  API-mode validation allows one history walk per Monitor process. A second
  concurrent request returns HTTP 503. The walk reports partial coverage if it
  stops at the 15-second deadline or the 20,000-entry limit before reaching genesis.
  Only a complete, valid chain with trusted keys can report verified signatures.
- **agent-signup** runs the service-mode (Postgres) console. If the service is not
  healthy, verification reports it as a non-fatal soft failure.

All generated credentials live in `deploy/.env` (gitignored). Re-running `compose-up.sh` is
idempotent; it re-bootstraps Vault (the dev server is in-memory) and reuses the `.env` values.
The demo agent's token is reused once `agent_accounts.py verify-token` confirms it against the
store; if it is missing or no longer verifies, the run stops with recovery choices instead of
re-keying. `AGENT_FORCE_ROTATE=1` deliberately mints a new token (the `demo` service is
recreated with it, since it reads the token only at startup).
