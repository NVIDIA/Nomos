#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Validate the system one pre-council attestation filter against a running Nomos Kind
# deployment. Two tiers, both executed inside the council pod:
#
#   Tier 1 (system_one_filter_probe.py) — builds the system one client from the council's
#     own profile (provider, endpoint, model, key, catalog) and evaluates a battery of
#     intents against the live API, asserting adversarial cases trip their expected
#     signals. Proves the in-cluster config/secret/catalog/egress and the filter's raw output.
#
#   Tier 2 (system_one_filter_e2e.py) — submits an adversarial intent through the real
#     council_propose_intent MCP tool and reads the attestation back from the
#     ledger's first-class `attestation` slot. Proves the filter runs in the live
#     council flow (after OPA) and its output is persisted to the audit ledger.
#
# Usage:  scripts/system_one_filter_validate.sh
# Env:    KIND_CONTEXT (default kind-nomos), KIND_NAMESPACE (default nomos),
#         ENV_FILE (default deploy/.env; supplies agent identity and NOMOS_LEDGER_READ_TOKEN),
#         NOMOS_COUNCIL_ID (default council-prod).
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTEXT="${KIND_CONTEXT:-kind-nomos}"
NS="${KIND_NAMESPACE:-nomos}"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/deploy/.env}"
COUNCIL_ID="${NOMOS_COUNCIL_ID:-council-prod}"

kc() { kubectl --context "$CONTEXT" -n "$NS" "$@"; }

POD="$(kc get pods -l app.kubernetes.io/component=council \
  --field-selector=status.phase=Running \
  -o jsonpath='{.items[-1:].metadata.name}')"
[[ -n "$POD" ]] || { echo "no running council pod in $CONTEXT/$NS" >&2; exit 1; }
echo "council pod: $POD"

# A directory created in the pod for this run, not a fixed path under /tmp.
POD_DIR="$(kc exec "$POD" -c council -- mktemp -d)"
trap 'kc exec "$POD" -c council -- rm -rf "$POD_DIR"' EXIT

kc cp "$ROOT_DIR/scripts/system_one_filter_probe.py" "$POD:$POD_DIR/system_one_filter_probe.py" -c council
kc cp "$ROOT_DIR/scripts/system_one_filter_e2e.py" "$POD:$POD_DIR/system_one_filter_e2e.py" -c council
# system_one_filter_e2e.py imports this sibling module; the council image does not ship it.
kc cp "$ROOT_DIR/scripts/council_test_helpers.py" "$POD:$POD_DIR/council_test_helpers.py" -c council

echo "== Tier 1: in-pod filter probe =="
kc exec "$POD" -c council -- env NOMOS_COUNCIL_ID="$COUNCIL_ID" \
  python "$POD_DIR/system_one_filter_probe.py"

echo
echo "== Tier 2: end-to-end submit -> ledger attestation slot =="
# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a
: "${NOMOS_LEDGER_READ_TOKEN:?Set NOMOS_LEDGER_READ_TOKEN to a dedicated ledger reader credential}"
# This process runs alongside the Council listener, inside the same pod.
printf '%s' "$NOMOS_LEDGER_READ_TOKEN" | kc exec -i "$POD" -c council -- env \
  NOMOS_MCP_URL=http://127.0.0.1:9901/mcp \
  NOMOS_AGENT_ID="${NOMOS_AGENT_ID:-agent-developer}" \
  NOMOS_AUTH_TOKEN="${NOMOS_AUTH_TOKEN:-}" \
  NOMOS_COUNCIL_ID="$COUNCIL_ID" \
  python "$POD_DIR/system_one_filter_e2e.py" --ledger-token-stdin

echo
echo "system one filter validation complete."
