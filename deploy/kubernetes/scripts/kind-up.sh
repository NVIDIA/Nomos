#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# One command to bring up a fully functioning Nomos dev system on local Kind:
# prompts for the required LLM key, auto-generates + persists all dev secrets to
# the gitignored deploy/.env, creates the cluster, builds/loads images, installs
# ingress-nginx, deploys (service mode: PostgreSQL + Vault transit + redis sentinel
# + gateway + council + monitor + executor/openshell + agent-signup + OPA),
# registers a demo agent, and verifies the running cluster.
#
#   deploy/kubernetes/scripts/kind-up.sh            # interactive
#   deploy/kubernetes/scripts/kind-up.sh -y         # non-interactive (deploy/.env must hold the LLM key)
#
# Flags: -y/--yes (non-interactive)  --skip-build  --regenerate-secrets  --agent-id ID
# Env:   KIND_CLUSTER_NAME NAMESPACE HELM_RELEASE (default nomos), SKIP_BUILD,
#        REGENERATE_SECRETS, AGENT_ID, AGENT_FORCE_ROTATE (=1 rotates an existing token)
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../scripts/dev-lib.sh
. "$SCRIPT_DIR/../../scripts/dev-lib.sh"

SKIP_BUILD="${SKIP_BUILD:-0}"
AGENT_ID="${AGENT_ID:-dev-agent}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    -y|--yes) NONINTERACTIVE=1 ;;
    --skip-build) SKIP_BUILD=1 ;;
    --regenerate-secrets) REGENERATE_SECRETS=1 ;;
    --agent-id) AGENT_ID="${2:?}"; shift ;;
    --agent-id=*) AGENT_ID="${1#*=}" ;;
    # Anchor the help block by content (not fixed line numbers) so it survives
    # header/license changes shifting the file.
    -h|--help) sed -n '/^# One command to bring up/,/^# Env:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
  shift
done
export NONINTERACTIVE="${NONINTERACTIVE:-0}" REGENERATE_SECRETS="${REGENERATE_SECRETS:-0}"

CHART_DIR="$ROOT_DIR/deploy/kubernetes/nomos"
VALUES_FILE="$ROOT_DIR/deploy/kubernetes/kind-values.yaml"
CLUSTER_CONFIG="$ROOT_DIR/deploy/kubernetes/kind-cluster.yaml"
INGRESS_MANIFEST="https://kind.sigs.k8s.io/examples/ingress/deploy-ingress-nginx.yaml"

# ── 1. preflight ────────────────────────────────────────────────────────
log "[1/9] Preflight"
require_cmd docker kind kubectl helm python3
docker info >/dev/null 2>&1 || die "docker daemon is not available"
inst="$(cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null || true)"
nclusters="$(kind get clusters 2>/dev/null | grep -c . || true)"
if [[ -n "$inst" && "$inst" -lt 512 ]]; then
  warn "fs.inotify.max_user_instances=$inst is low (you have ${nclusters:-0} kind cluster(s))."
  warn "If pods hang with network timeouts (kube-proxy 'too many open files'), raise it:"
  warn "  sudo sysctl -w fs.inotify.max_user_instances=1280 fs.inotify.max_user_watches=1048576"
fi
ok "docker / kind / kubectl / helm present"

# ── 2. LLM key (required) ───────────────────────────────────────────────
log "[2/9] LLM API key (required — the council validates llm_backends at boot)"
if needs_nvidia_api_key; then
  prompt _k "NVIDIA_API_KEY" "" secret
  [[ -n "$_k" ]] && env_set NVIDIA_API_KEY "$_k"
  unset _k
fi
if needs_nvidia_api_key; then
  die "The council config requires NVIDIA_API_KEY. Set it in deploy/.env, or set" \
    "ALLOW_MISSING_NVIDIA_API_KEY=1 if you have configured a non-NVIDIA backend."
fi
[[ -n "$(env_get NVIDIA_API_KEY)$(env_get ANTHROPIC_API_KEY)$(env_get OPENAI_API_KEY)" ]] \
  || die "Set NVIDIA_API_KEY, or populate deploy/.env with a configured backend key."
ok "LLM key present (stored in $ENV_FILE)"

# ── 3. dev secrets (generate + persist) ─────────────────────────────────
log "[3/9] Dev secrets (auto-generated, persisted to deploy/.env)"
for k in REDIS_PASSWORD MONITOR_REDIS_PASSWORD COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY COUNCIL_MANAGEMENT_TOKEN \
         MONITOR_INTERNAL_TOKEN MONITOR_MCP_PROXY_TOKEN MONITOR_DASHBOARD_PASSWORD \
         NOMOS_SIGNUP_ADMIN_PASSWORD NOMOS_SIGNUP_COUNCIL_ADMIN_PASSWORD \
         POSTGRES_PASSWORD VAULT_DEV_ROOT_TOKEN; do
  gen_or_keep "$k" >/dev/null
done
default_or_keep MONITOR_DASHBOARD_USER admin >/dev/null
default_or_keep NOMOS_SIGNUP_ADMIN_USER admin >/dev/null
default_or_keep NOMOS_SIGNUP_COUNCIL_ADMIN_USER council-admin >/dev/null
ok "secrets ready ($([[ "$REGENERATE_SECRETS" = 1 ]] && echo regenerated || echo 'generated if missing'))"

OVERRIDE="$(mktemp)"; chmod 600 "$OVERRIDE"
trap 'rm -f "$OVERRIDE"' EXIT
emit() {
  printf '    %s: ' "$1"
  # Pass secrets on stdin. YAML needs single code-point escapes for non-ASCII text.
  env_get "$2" | PYTHONIOENCODING=utf-8 python3 -c '
import json
import sys

quoted = json.dumps(sys.stdin.read().rstrip("\n"), ensure_ascii=False)
print(quoted.encode("ascii", "backslashreplace").decode("ascii"))
'
}
{
  echo "secrets:"
  echo "  stringData:"
  emit redisPassword REDIS_PASSWORD
  emit monitorRedisPassword MONITOR_REDIS_PASSWORD
  emit councilRedisAccountIntegrityKey COUNCIL_REDIS_ACCOUNT_INTEGRITY_KEY
  emit councilManagementToken COUNCIL_MANAGEMENT_TOKEN
  emit monitorInternalToken MONITOR_INTERNAL_TOKEN
  emit monitorMcpProxyToken MONITOR_MCP_PROXY_TOKEN
  emit monitorDashboardUser MONITOR_DASHBOARD_USER
  emit monitorDashboardPassword MONITOR_DASHBOARD_PASSWORD
  emit signupAdminUser NOMOS_SIGNUP_ADMIN_USER
  emit signupAdminPassword NOMOS_SIGNUP_ADMIN_PASSWORD
  emit signupCouncilAdminUser NOMOS_SIGNUP_COUNCIL_ADMIN_USER
  emit signupCouncilAdminPassword NOMOS_SIGNUP_COUNCIL_ADMIN_PASSWORD
  emit postgresPassword POSTGRES_PASSWORD
  emit vaultDevRootToken VAULT_DEV_ROOT_TOKEN
  emit nvidiaApiKey NVIDIA_API_KEY
  emit anthropicApiKey ANTHROPIC_API_KEY
  emit openaiApiKey OPENAI_API_KEY
  emit systemOneApiKey SYSTEM_ONE_API_KEY
} > "$OVERRIDE"

# ── 4. cluster ──────────────────────────────────────────────────────────
log "[4/9] Kind cluster '$KIND_CLUSTER_NAME'"
if kind get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER_NAME"; then
  ok "cluster exists"
else
  kind create cluster --name "$KIND_CLUSTER_NAME" --config "$CLUSTER_CONFIG"
  ok "cluster created"
fi

# ── 5. images ───────────────────────────────────────────────────────────
log "[5/9] Build + load images"
if [[ "$SKIP_BUILD" = "1" ]]; then
  ok "SKIP_BUILD=1 — reusing loaded images"
else
  "$SCRIPT_DIR/build-kind-images.sh" "$KIND_CLUSTER_NAME"
fi

# ── 6. ingress-nginx ────────────────────────────────────────────────────
log "[6/9] ingress-nginx"
kc apply -f "$INGRESS_MANIFEST" >/dev/null
if ! kc -n ingress-nginx wait --for=condition=Ready pod \
       -l app.kubernetes.io/component=controller --timeout=120s >/dev/null 2>&1; then
  warn "controller not ready; re-triggering the admission-cert jobs and retrying"
  kc -n ingress-nginx delete job ingress-nginx-admission-create ingress-nginx-admission-patch \
     --ignore-not-found >/dev/null 2>&1 || true
  kc apply -f "$INGRESS_MANIFEST" >/dev/null
  kc -n ingress-nginx wait --for=condition=Ready pod \
     -l app.kubernetes.io/component=controller --timeout=180s >/dev/null 2>&1 \
     || die "ingress-nginx controller did not become ready"
fi
# Controller Ready != admission webhook serving. helm's Ingress apply (step 7) gets
# "connection refused" to validate.nginx.ingress.kubernetes.io until the admission
# Service has ready endpoints; wait for them so the deploy doesn't race the webhook.
for _ in $(seq 1 60); do
  [[ -n "$(kc -n ingress-nginx get endpoints ingress-nginx-controller-admission \
            -o jsonpath='{.subsets[*].addresses[*].ip}' 2>/dev/null)" ]] && break
  sleep 2
done
ok "ingress-nginx ready (controller + admission webhook)"

# ── 7. deploy ───────────────────────────────────────────────────────────
log "[7/9] Deploy (helm upgrade --install, service mode)"
# No --wait: the vault-bootstrap post-install hook must run while council/executor
# init-gates wait on it; --wait would block the council ahead of the hook → deadlock.
profile_args=()
if [[ -n "${KIND_COUNCIL_PROFILE_FILE:-}" ]]; then
  [[ -f "$KIND_COUNCIL_PROFILE_FILE" ]] || die "KIND_COUNCIL_PROFILE_FILE does not exist: $KIND_COUNCIL_PROFILE_FILE"
  profile_args+=(--set-file "council.configOverride=$KIND_COUNCIL_PROFILE_FILE")
fi
helmc upgrade --install "$HELM_RELEASE" "$CHART_DIR" \
  -n "$NAMESPACE" --create-namespace \
  -f "$VALUES_FILE" -f "$OVERRIDE" "${profile_args[@]}" --timeout 10m
ok "release applied (vault bootstrapped via post-install hook)"

# ── 8. waits ────────────────────────────────────────────────────────────
# wait_rollout prints a concise, actionable reason (never a bare kubectl "timed out
# waiting for the condition") and then PROMPTS to wait longer or give up — it returns
# non-zero only if the operator gives up (or, with -y, after the timeout).
log "[8/9] Wait for backends + workloads"
wait_rollout statefulset nomos-postgres 180 || die "gave up on postgres — fix the cause above, then re-run"
wait_rollout deployment  nomos-vault     150 || die "gave up on vault — fix the cause above, then re-run"
notready=""
for d in council council-gateway council-grpc monitor executor-openshell openshell opa agent-signup; do
  wait_rollout deployment "nomos-${d}" 300 || notready="${notready} ${d}"
done
[[ -n "$notready" ]] && warn "not ready:${notready} (see diagnostics above) — council rollout must finish before account registration and verification"
# readyReplicas can still count the old council pod just after Helm changes its
# config checksum. Wait for the Deployment to observe and finish the new rollout
# before account operations or the functional check can run against that pod.
if ! kcn rollout status deployment/nomos-council --timeout=300s; then
  diagnose_workload deployment nomos-council 300
  die "council rollout did not complete — fix the cause above, then re-run"
fi
ok "workloads settled"

# ── 9. register agent + verify ──────────────────────────────────────────
log "[9/9] Register demo agent + verify"
# Query the same account store the council uses. An existing account's raw token
# cannot be recovered from the store, and a Compose token in the shared .env
# must not be mistaken for a Kind token. Never rotate without explicit intent.
account_cli() {
  kcn exec deploy/nomos-council -c council -- python scripts/agent_accounts.py "$@"
}
parse_rotation_token() {
  python3 -c '
import json
import sys

token = json.load(sys.stdin).get("token")
print(token if isinstance(token, str) else "")
'
}
show_rc=0
show_error="$(account_cli show --json "$AGENT_ID" 2>&1 >/dev/null)" || show_rc=$?
case "$show_rc" in
  0) account_status=exists ;;
  1)
    [[ "$show_error" == *"does not exist"* ]] \
      || { printf '%s\n' "$show_error" >&2; die "could not look up Kind account '$AGENT_ID'"; }
    account_status=absent
    ;;
  3) printf '%s\n' "$show_error" >&2; die "could not reach the Kind account store to look up '$AGENT_ID'" ;;
  *) printf '%s\n' "$show_error" >&2; die "could not look up Kind account '$AGENT_ID' (exit $show_rc)" ;;
esac
unset show_error

AGENT_TOKEN=""
case "$account_status" in
  absent)
    AGENT_TOKEN="$("$SCRIPT_DIR/kind-register-agent.sh" "$AGENT_ID" \
      | sed -n 's/^AGENT_TOKEN=//p' | tail -n1)" \
      || die "Kind agent registration failed for '$AGENT_ID'"
    [[ -n "$AGENT_TOKEN" ]] || die "Kind agent registration returned no token for '$AGENT_ID'"
    account_status=created
    ;;
  exists)
    case "${AGENT_FORCE_ROTATE:-0}" in
      1|true|yes)
        rotated="$(account_cli rotate-token --json "$AGENT_ID")" \
          || die "Kind token rotation failed for '$AGENT_ID'"
        AGENT_TOKEN="$(printf '%s\n' "$rotated" | parse_rotation_token)" \
          || die "Kind token rotation returned invalid JSON for '$AGENT_ID'"
        [[ -n "$AGENT_TOKEN" ]] || die "Kind token rotation returned no token for '$AGENT_ID'"
        unset rotated
        account_status=rotated
        ;;
      *)
        stored_id="$(env_get NOMOS_AGENT_ID)"
        stored_token="$(env_get NOMOS_AUTH_TOKEN)"
        if [[ "$stored_id" != "$AGENT_ID" || -z "$stored_token" ]]; then
          warn "Kind account '$AGENT_ID' exists but $ENV_FILE has no matching NOMOS_AGENT_ID/NOMOS_AUTH_TOKEN pair"
          die "restore the Kind token, select a new --agent-id, or explicitly set AGENT_FORCE_ROTATE=1"
        fi
        verify_rc=0
        printf '%s' "$stored_token" | kcn exec -i deploy/nomos-council -c council -- \
          python scripts/agent_accounts.py verify-token --token-stdin \
          --expect-council council-prod "$AGENT_ID" >/dev/null || verify_rc=$?
        case "$verify_rc" in
          0) AGENT_TOKEN="$stored_token"; ok "Kind account '$AGENT_ID' exists; saved token verified" ;;
          3) die "could not reach the Kind account store to verify '$AGENT_ID'" ;;
          *)
            warn "Kind account '$AGENT_ID' exists but the token in $ENV_FILE does not authenticate it"
            die "restore the Kind token, select a new --agent-id, or explicitly set AGENT_FORCE_ROTATE=1"
            ;;
        esac
        unset stored_id stored_token
        ;;
    esac
    ;;
esac

if [[ "$account_status" = created || "$account_status" = rotated ]]; then
  env_set NOMOS_AGENT_ID "$AGENT_ID"; env_set NOMOS_AUTH_TOKEN "$AGENT_TOKEN"
  ok "$account_status Kind agent '$AGENT_ID' (token saved to $ENV_FILE)"
fi

AGENT_ID="$AGENT_ID" AGENT_TOKEN="$AGENT_TOKEN" "$SCRIPT_DIR/kind-verify.sh" \
  || die "verification failed — see the checks above"

# ── summary ─────────────────────────────────────────────────────────────
cat <<EOF

${C_G}${C_B}Nomos dev stack is up and verified.${C_0}

Add to /etc/hosts:  127.0.0.1 mcp.nomos.local monitor.nomos.local signup.nomos.local

  council /mcp : http://mcp.nomos.local/mcp     Bearer: $(env_get MONITOR_MCP_PROXY_TOKEN)
  monitor      : http://monitor.nomos.local/    $(env_get MONITOR_DASHBOARD_USER) / $(env_get MONITOR_DASHBOARD_PASSWORD)
  agent-signup : https://signup.nomos.local/    $(env_get NOMOS_SIGNUP_ADMIN_USER) / $(env_get NOMOS_SIGNUP_ADMIN_PASSWORD)
                 council-create login:          $(env_get NOMOS_SIGNUP_COUNCIL_ADMIN_USER) / $(env_get NOMOS_SIGNUP_COUNCIL_ADMIN_PASSWORD)
  demo agent   : ${AGENT_ID}  (token in deploy/.env: NOMOS_AUTH_TOKEN)

All dev credentials live in ${ENV_FILE} (gitignored). Re-run kind-up.sh anytime
(idempotent); --regenerate-secrets to rotate; kind-down.sh to tear down.
EOF
