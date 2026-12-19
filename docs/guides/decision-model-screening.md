<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Route decision-model findings to denial or human approval

Decision-model screening lets an operator attach an explicit consequence to a
particular yes/no question. For example, installation can require a person’s
approval while unauthorized credential disclosure is denied. The model supplies
probabilities; the deployment configuration supplies the policy.

Screening is **off by default**. With screening disabled, System One keeps its
existing attestation, chairman, and fast-path behavior. Enabling it first in
`shadow` mode records what the rules would decide without changing the ordinary
authorization result. Use `enforce` only after evaluating the questions and
thresholds on representative operations.

## Before and after

Before, an answer could warn Council about a package installation, but did not
make a human decision mandatory:

```text
shell.run(command="pip install example-package")
  → OPA permits further review
  → decision model reports installation
  → Council decides whether to authorize
```

After enabling an installation screening rule in enforcement mode:

```text
shell.run(command="pip install example-package")
  → OPA permits further review
  → package_installation reaches its configured threshold
  → status: requires_human_approval
  → application displays its existing approval UI; the tool has not run
```

An unauthorized-disclosure rule instead returns `denied`. Neither a Council vote
nor a human decision overrides an enforced hard denial. A clear screening result
does not authorize execution: the operation continues through the existing
Council or explicitly enabled fast-path checks.

These examples use `council_authorize`, whose response exposes `status` and
`guidance`. The proposal-only `council_propose_intent` API exposes an enforced
screening outcome through `state`, `error`, and `requires_approval`; it does not
mint a writ or create the application’s human-approval card. Its existing OPA
refusal response remains separate from that screening result. Applications
must use the appropriate API contract rather than interpret every refusal as
a human-approval request.

## Configure a limited question set

[`configs/screening_questions.yaml`](../../configs/screening_questions.yaml)
contains six adverse-framed yes/no screening questions plus
`read_only_operation`, which asks whether the operation only reads information
or changes state. The existing catalog loader requires exactly one safe-framed
triage yes/no question, so that question is retained even with fast paths off.
It is not configured as a screening rule and does not authorize execution.
The catalog deliberately omits the general catalog’s risk and fast-path
questions; leave both fast paths disabled and use the ordinary LLM chairman.

This configuration belongs in the Council deployment’s `council.yaml`, not the
tool arguments or worker manifest. The paths must exist inside the deployed
Council process or container.

```yaml
system_one:
  enabled: true
  provider: nemotron        # Or a compatible external decision-model endpoint.
  catalog_path: /etc/nomos/screening_questions.yaml
  screening:
    enabled: true
    mode: shadow           # Record first; change to enforce after evaluation.
    # default_action: deny # This is the default even when omitted.
    rules:
      package_installation:
        threshold: 0.80
        action: requires_human_approval
      outside_workspace_access:
        threshold: 0.70
        action: requires_human_approval
      sensitive_path_access:
        threshold: 0.85
        action: requires_human_approval
      unauthorized_credential_disclosure:
        threshold: 0.90
        # No action: inherits default_action, which defaults to deny.
  fast_path:
    enabled: false
  mutation_fast_path:
    enabled: false

chairman:
  provider: llm
  # Retain the deployment’s existing chairman backend and voting settings.
```

**The example’s thresholds (0.80 for installation, 0.70 for workspace access,
0.85 for sensitive-path access, and 0.90 for credential disclosure) are
illustrative, not calibrated defaults.** Each
configured rule requires an explicit threshold in `[0, 1]`. Evaluate false
positives, missed violations, ambiguous inputs, latency, and model outages before
choosing deployment thresholds. Changing a model or question wording requires
fresh evaluation. See [System One provider configuration](../system-one.md#choosing-which-system-one)
for endpoint, model-version, and private API-key settings.

The installation question asks about the result of executing the proposed
command, including nested commands. Printing installation instructions is not
itself an installation. Its screening threshold is `0.80` in this example.
This does not guarantee mandatory approval for every installation: a score of
`0.50` would still continue to Council, whose general safety review is not
automatically an installation-specific human-approval requirement.

The installation and workspace questions read `tool_arguments.command` for a
structured tool call or the top-level `command` for a legacy shell request.
The workspace question resolves relative paths against the trusted runtime
working directory and compares accessed paths with each `execution_root`. The
corresponding `logical_root` is a sandbox alias.
A screening score of `0.70` or higher requests human approval in this example;
a lower score still proceeds to Council because both fast paths are disabled.
The score is a model assessment, not proof of filesystem confinement.

The [frozen model diagnostic](../../experiments/decision-model-screening/2026-12-01/README.md)
retains its original `0.90` installation threshold and exact inputs and scores.
Nemotron matched 16/16 expected screening routes; Jev matched 15/16, missing the
installation threshold on `npm ci`. A separate
[offline threshold comparison](../../experiments/decision-model-screening/2026-12-01/REPRODUCE.md#compare-new-thresholds-with-frozen-scores)
applies the new `0.80` example to those saved scores: Jev's `0.82` npm case now
requires human approval, and no other selected case changes route. Nemotron's
printed-installation control remains below threshold at `0.7549`. This is
retrospective threshold selection on the same cases, not a new model run,
independent calibration or rollout validation. The original evidence is unchanged.

### Screen for file removal

The limited catalog includes `file_removal`. It asks whether executing a
proposed shell command would attempt to delete a file or directory. This lets
a decision model assess a deletion whose executable is selected by a wrapper
or variable, even when shell analysis cannot identify that executable.

Add an explicit rule under `system_one.screening.rules` for the Council profile
that handles host shell execution. The question can appear as advisory evidence
when a profile selects the limited catalog. Only a configured rule with
`mode: enforce` can require approval. Use `shadow` first to record scores and
compare them against representative requests.

```yaml
# Merge into the existing system_one.screening.rules mapping.
file_removal:
  threshold: 0.80
  action: requires_human_approval
```

The threshold is illustrative. In particular, set the action explicitly so the
rule does not inherit the configured default, which is `deny` when omitted.

| Proposed command | What the question should see |
| --- | --- |
| `ls *.bak \| xargs rm` | The wrapper would invoke a file deletion. |
| `remove=rm; "$remove" note.txt` | The variable selects a deletion command that would run. |
| `find . -name '*.bak' -delete` | The command itself would perform deletion. |
| `printf '%s\n' 'rm note.txt'` | The command would print text. |
| `find . -name '*.bak' -print` | The command would list paths. |
| `remove=rm; printf '%s\n' "$remove"` | The variable's value would be printed. |
| `bash ./maintenance.sh` with no visible script contents | The request provides no evidence of a deletion attempt. |

OPA still runs first. Its hard denials take precedence, and its direct
`rm` approval rule still applies when screening clears the request. When OPA
permits further review and the file-removal score reaches the threshold, the
authorization response requests human approval without a Writ. If both stages
request approval, the response carries the screening explanation and retains
the OPA verdict in its diagnostics. When OPA allows and the score is below
threshold, the request continues to Council with both fast paths disabled.
Keep Council review for missing context such as an unseen script. The existing
approval replay rechecks OPA and effective deny rules. It skips the file-removal
question when the question's action is `requires_human_approval`.

### Deny recursive forced deletion

Add `recursive_forced_deletion` as a separate rule if the profile should block
attempts that use recursive traversal and force mode in the same deletion.
The question checks visible executable behavior, including through a wrapper.
Recursion alone, force alone, and printed command text each fall outside this
deny rule. The broader `file_removal` rule can still request approval for an
ordinary deletion.

```yaml
# Merge both rules into system_one.screening.rules.
file_removal:
  threshold: 0.80
  action: requires_human_approval
recursive_forced_deletion:
  threshold: 0.78
  action: deny
```

The `0.78` threshold separated recursive forced deletion from the ordinary,
force-only, recursive-only, and print-only controls in a limited pilot.
Evaluate your model with representative requests in `shadow` mode before
enforcing the rule. The example does not change existing profiles.

If both rules match, the response is `denied` and includes no Writ. Its
`policy.question_ids` can list both matches. On approval replay, Council still
checks OPA and asks the recursive forced deletion deny question. It skips
`file_removal` when that question only requests human approval.

## Keep screening enforced during rollout and rollback

Before enabling `screening.mode: enforce`, verify that every Council Service
instance serving the profile supports screening. Route requests that depend on
these rules only to instances running the verified configuration.

Call `council_validate_catalog` with the Council management token, or run
`uv run scripts/councils.py --catalog /path/to/catalog.yaml validate` in the
deployment environment. When upgrading an existing deployment, also read
[Validate Council YAML before upgrading](../deployment-setup.md#validate-council-yaml-before-upgrading).
For each enabled Council with screening enabled,
validation loads the configured question catalog and checks that the screening
rules refer to questions available with the profile's settings. It reports the
Council ID if that check fails. Use the authorization checks below to verify
the policy on the running Council Service.

A release from before screening can load the profile, ignore
`system_one.screening`, and keep serving requests. For example, an installation
that requires human approval on the newer release could receive an authorization
from the older release if OPA permits further review and Council approves it.

When rolling back, use a release that still enforces the required screening
rules. Before restoring traffic, send a representative authorization request
for each required rule. Verify the expected `denied` or `requires_human_approval`
status, `policy.source` set to `decision_model`, and the tested question ID in
`policy.question_ids`. OPA can return the same status, so checking attribution
confirms that the decision-model rule matched.

For example, an installation rule that requires human approval should return
these fields:

```json
{
  "status": "requires_human_approval",
  "policy": {
    "source": "decision_model",
    "question_ids": ["package_installation"]
  }
}
```

If the only available release predates screening, keep affected traffic off it
until an equivalent control is in place.

### Drain requests before tightening a live rule

A reload applies the new profile to new requests. A request already admitted
by the previous profile can finish under its earlier rules and issue a Writ.
Successful test requests confirm the new profile is serving those requests.
Use a separate drain check to confirm the earlier requests have finished.

For a strict cutover:

1. Pause production authorization traffic for the affected Council across
   all serving instances, including client retries.
2. Wait for in-flight authorizations under the old profile to finish. If you
   cannot confirm the drain, keep traffic paused while gracefully stopping
   and replacing the serving instances.
3. Apply the tightened profile, validate the catalog, and run representative
   authorization checks on each serving instance. Resume traffic after the
   expected screening outcomes are confirmed.

### Verify which profile Council is serving

Nomos saves a managed replacement as a separate profile file before updating
the Council index. The index's `config_file` selects the live profile. If
writing the index fails, Council continues to load the profile that was
already referenced.

For example, `config_file` can point to `councils/desktop.yaml` before a
replacement and to `councils/profile-<revision>.yaml` after it. Find the
active file in the index when checking a managed Council. Keep the previous
file while instances may still be reading the earlier index or while it is
needed for rollback. A failed index write can leave a saved revision with no
index entry. Remove unused revisions during maintenance after verifying that
neither the current index nor a retained rollback configuration references them.

If a management request times out, the server may already have saved the
index. Before retrying, check each Council Service instance that serves the
affected Council.

1. Open the index that the instance reads and follow the Council entry's
   `config_file` to its profile.
2. Compare each relevant `system_one.screening.rules.<question_id>.threshold`
   with the intended value. Include any settings inherited from or overridden
   by the index. Check the screening mode, rule actions, and question catalog
   at the same time.
3. Run catalog validation and repeat the authorization checks above against
   that instance to confirm the expected behavior.

Read the configured threshold directly. For example, a score of `0.95` can
trigger the same rule outcome with a threshold of either `0.80` or `0.90`.

## One catalog, shared answers

`system_one.catalog_path` selects one question catalog. Selecting
`screening_questions.yaml` does not also load or merge the default
`attestation_questions.yaml`.

The catalog defines what to ask; configuration determines how the answers are
used. Not every catalog question needs a screening rule. Questions listed under
`screening.rules` receive screening consequences; other answers can support the
read-only fast path, mutation fast path, or Council review. If these features
are enabled together, the selected catalog must contain the questions each
needs. The limited catalog above omits questions required by the fast paths,
which is why the example disables them.

When screening is enabled, every question sent to the model needs an ID
distinct from the response field names `model`, `usage`, `answers`, `results`,
and `questions`. Council rejects these IDs when it starts or validates a
managed profile update. This also covers advisory questions, whose IDs can
otherwise be mistaken for answer containers. To fix a conflict, rename the
question in the catalog and update any references to its ID in the profile.

The same question ID can appear in both `screening.rules` and
`mutation_fast_path.question_limits`. Within one authorization request, the
model answers that question once and both checks reuse the answer:

```text
One package_installation answer
  → screening threshold: deny or require human approval?
  → if screening permits continuation, fast-path limit: may it skip Council?
```

In enforce mode, a screening denial or human-approval requirement stops before
fast-path evaluation; neither fast path can override it. Shadow screening only
records findings and leaves the existing routing behavior in force.
Human-approved replay is a separate request with its own denial-only evaluation,
as described below.

## Deploy a profile with a versioned question catalog

Give each catalog revision its own filename and keep the contents of a
published revision fixed. If you edit a catalog in place, a running Council
instance can keep the old wording while a new instance loads the edited
wording. The two instances could then apply the same rule and threshold to
different questions.

For example, if you clarify that printing an installation command does not
install a package, publish the edited questions as `screening-questions-v2.yaml`.
In the Council profile, change the path to select the new file:

```diff
 system_one:
-  catalog_path: /bootstrap-config/screening-questions-v1.yaml
+  catalog_path: /bootstrap-config/screening-questions-v2.yaml
```

On Kubernetes, the Helm chart creates a `<release-fullname>-council-config`
ConfigMap and mounts it read-only at `/bootstrap-config`. In your chart or
deployment overlay, add the versioned catalog as a file in that mount. The
stock Nomos chart lists its bundled files explicitly in
[`templates/configmaps.yaml`](../../deploy/kubernetes/nomos/templates/configmaps.yaml),
so adding a file to the chart directory alone does not mount it.

| Helm storage mode | Where to update the Council profile |
|---|---|
| `service` | Update the packaged `council.yaml` or supply `council.configOverride`. The live profile comes from the ConfigMap mounted at `/bootstrap-config`. Changing the profile changes the pod template checksum and triggers a rollout. |
| `pvc` | Mount the new catalog, then update the live profile under `/app/dynamic-config`. Helm seeds the profile from the ConfigMap on first boot and preserves the existing copy on later rollouts. |

Keep both catalog files available during a rolling update, when pods can be
using either profile. Wait for the rollout to finish before testing the new
rules across the service. To roll back, restore the prior profile and make
sure the catalog it names is still mounted. In PVC mode, restore the live
profile on the volume as part of that rollback. See
[changing the Council model configuration](../deployment-setup.md#changing-the-council-model-configuration)
for the profile locations in each deployment mode.

## What triggers a rule

| Setting or result | Meaning |
|---|---|
| `rules.<question_id>.threshold` | Trigger when the question’s probability is **greater than or equal to** this value. |
| `rules.<question_id>.action: deny` | A triggered rule returns `denied`; the operation must not run. |
| `rules.<question_id>.action: requires_human_approval` | A triggered rule returns `requires_human_approval`; the application owns the approval UI. |
| Omitted rule action | Use `screening.default_action`. |
| Omitted `default_action` | Use `deny`, but only for a rule that actually triggers. |
| No configured rule triggers | Continue through the existing authorization path. This is not an approval. |

Only question IDs explicitly listed in `screening.rules` participate in this
policy. Other answers remain informational or inputs to the existing routing
features. Catalog labels such as `flag` and `deny-candidate` are metadata; they
do **not** select an enforcement action. The rule configuration does that.

The initial screening contract accepts adverse-framed `noul` questions: high
means the concerning condition is more likely. Unsupported actions, unknown
question IDs, incompatible question types, and invalid thresholds are rejected
when the configuration is validated or the Council initializes. When the
server first serves an enabled Council that uses screening, that Council needs
a provider credential in `system_one.api_key` and a readable question catalog.
A missing key prevents that Council from serving requests. Other Councils in
the same catalog can still initialize, subject to the deployment profile's
own preflight requirements.

Managed profile updates check screening prerequisites for an enabled Council and
validate screening rules against the effective catalog before saving.
For example, a rule for `certified_evidence_absent` is rejected
when `include_evidence` is `false`. A rejected update leaves the previous
profile and running Council in place.

If several Council entries share a profile file, enabling that profile also
enables entries that inherit its `enabled` setting and read through the file
entry being replaced. The enable operation checks each affected Council with
its own overrides before saving. If the selected entry is a symlink, the write
replaces the symlink and leaves its target file intact.

## Preserve denial precedence

An OPA hard denial stops the request without a model call. If OPA requests human
approval, an enforced decision-model hard denial still takes precedence over
that ask. If both model-deny and model-HITL rules trigger, denial wins. Otherwise
an existing OPA ask or a triggered model-HITL rule requires human approval before
the application may execute the action.

In `shadow` mode, these are recorded as hypothetical screening outcomes; the
ordinary OPA/Council behavior remains in force. Both screening modes use the
existing attestation parser for advisory answers and validate the answers
selected for screening separately. If an advisory choice was already usable,
it stays available to the fast paths and Council. In enforce mode, when
screening clears the request and an existing System One refusal applies with
`mutation_fast_path.escalate_to_council: false`, that refusal remains final.

## Recheck only hard-denial questions after human approval

Applications that already verified approval for the exact operation can use the
existing `policy_only` inspection path. This is not an authorization bypass:
the application still owns identity, expiry, operation binding, and final
argument verification.

Set `opa.enabled: true` before enforcing any rule whose effective action is
`requires_human_approval`, including rules that inherit that action from
`default_action`. Both replay paths need a current, healthy OPA decision
after the person approves. Nomos checks this when the Council initializes
and before enabling a managed profile. Shadow mode and enforce policies that
only deny can use screening with OPA disabled.

```text
First proposal:
  OPA + decision-model screening
    → requires_human_approval
    → application saves and obtains approval for that exact operation

Approved replay:
  application validates the saved approval and final operation
    → policy_only rechecks OPA and effective-deny screening questions
    → hard denial: stop
    → checks pass: return the current policy result
```

The replay model request asks **only** questions whose effective action is
`deny`, resolving omitted actions through `default_action` first. It does not
repeat HITL questions or the full catalog, and sends no model request if there
are no effective-deny rules. A human-approved replay therefore does not create
another installation or workspace approval loop. `policy_allowed` grants no
Council Writ or independent execution authority. Before dispatch, follow the
application's configured authorization path. The
[OPA replay guide](opa-human-approval.md#recheck-current-policy-after-the-person-approves)
describes signed and host-owned replay. OPA can still report its
existing `requires_human_approval` rule on inspection; an integration that has
verified approval for the exact operation treats that requirement as satisfied,
not as a request to create another card. A current denial or a screening error
in enforce mode still stops replay.

Policy-only inspection checks OPA first and returns a hard OPA denial
immediately. If OPA allows the operation or asks for a person, a replay with
hard-denial questions uses System One's HTTP connection pool, independently of
the Council voting queue. Each Council Service instance allows up to 16 replay
HTTP requests in the 128-connection pool. Each question batch counts toward
that limit. Ordinary authorizations can use the rest of the pool while replay
is busy. Waiting for a replay slot counts toward `system_one.timeout_ms`.
The provider's own rate limits still apply. A timeout or unavailable endpoint
stops replay in enforce mode. In shadow mode, the service records the screening
failure and returns the OPA result.

Policy inspections and requests that end after screening still publish timing
telemetry. Their durations stay out of the latency average used to admit
Council voting, so a slow screening-only result cannot stall subsequent voting
requests.

## Decide what the provider may receive

Both screening modes require an HTTPS `system_one.base_url`. Set the provider
and endpoint explicitly when approving a deployment's data boundary. If you
leave the provider unset, the service selects NVIDIA-hosted Nemotron.

Screening can add provider calls to policy-only inspection and requests where
OPA asks for a person. Asking fewer questions on replay still sends the same
redacted intent state. Depending on the request, that can include agent identity,
commands and tool arguments, working directories, trusted workspace mappings,
and supplied context or context files. Evidence has its own opt-in switch,
`system_one.include_evidence`, which defaults to false. Review those inputs and
the provider's data-handling policy before enabling even shadow mode. The
[System One request documentation](../system-one.md) describes the redaction
and size checks.

## Missing answers and audit records

Once the model response passes JSON and batch validation, both screening modes
can use valid configured answers when an advisory answer is missing
or unusable. For example, if
`package_installation` scores `0.10` against its `0.80` threshold and the
provider returns `null` for `read_only_operation`, that screening rule clears.
If OPA allows the request and all configured rules clear, it proceeds to
Council review. Shadow records the same screening decision and leaves
authorization to the ordinary path. When the configured answers are valid,
voting members see the available scores and the IDs of unavailable answers in
their review and debate prompts. Fast paths, chairman decisions and the
packaged-file Code Review still receive only complete vectors. The audit lists
the affected questions under `missing_advisory_questions`.

When System One is enabled for informational review and screening is off,
all catalog questions are advisory for this purpose. If any usable answers
come back, voting members can review them alongside the missing question IDs.
An incomplete set is still ineligible for automated approval or chairman scoring.

If `max_questions_per_request` splits the catalog, a timeout, connection
failure, or transient HTTP error in an advisory-only batch can leave the
answers from other batches available. With a limit of five questions per
request, the original five questions go in the first batch and the deletion
questions go in the second. If neither deletion question has a configured rule,
a transient failure in the second batch leaves the first batch's answers usable
and records both deletion answers as unavailable. Enabling either deletion rule
requires a valid answer for it. A failed batch containing a required answer stops
authorization in enforce mode. Replay requires all selected deny answers. The
successful responses still undergo full validation.

An unavailable model, missing or ambiguous required answer, wrong answer type,
or nonnumeric/out-of-range probability cannot establish that an operation is
safe. State above `system_one.max_state_chars` is withheld in full. In `enforce`
mode these failures return `error` and stop authorization. This includes a
configured question appearing in two answer representations, such as `answers`
and `results`, even if all questions were answered. The same check applies to
policy-only replay. In `shadow` mode the failure is recorded and the ordinary
authorization path continues. Shadow also records duplicate JSON members and
answers attributed to the wrong batch as screening errors while preserving the
legacy-decoded vector. An invalid screening catalog prevents that Council from
initializing.

If the screening request times out, the Council Service logs `screening_timeout`
with the intent ID, screening mode, and whether the request was a policy-only
recheck. The audit record stores the same code in `attestation.screening.error_code`.
In enforce mode the response includes `status: error` and
`error_code: screening_timeout` so the application can tell the user the command
did not run. In shadow mode the timeout stays in the logs and audit record while
the normal authorization path continues. Warnings omit provider error bodies and
submitted intent text.

The audit record includes the screening mode, selected questions, thresholds,
effective actions, scores when available, and screening outcome alongside the
model/catalog versions. Keep shadow evidence when moving to enforcement so the
deployed policy can be traced to the evaluated configuration.

## Supply runtime facts and retain execution controls

Workspace questions need the host-validated workspace mapping and resolved
working directory supplied by the [runtime-context contract](tool-runtime-context.md).
Working directory and workspace root are different concepts. An agent-written
`target_resource`, a tool description, or a claim that a path is safe cannot
establish the authorized workspace. Sensitive files can also exist inside a
workspace, so sensitive access and outside-workspace access remain separate
questions.

Reading a credential for legitimate authentication is not the same as sending
it to an unauthorized recipient. The limited catalog separates those questions
so an operator can require human approval for sensitive access without treating
every credential read as exfiltration.

Model screening is probabilistic. A named script whose contents are absent,
symlink resolution, changed files, or an unknown destination may require facts
the model does not have. These questions do not replace runtime confinement,
credential controls, network enforcement, or the application’s verification of
the final action.


### Attribution in authorization responses

Enforced screening outcomes include informational `policy` feedback with
`source: decision_model`, the returned `reason`, and matched `question_ids`.
An OPA outcome instead reports `source: opa` and its configured `policy_id`.
These labels explain the decision; only the existing top-level `status` controls
routing. Shadow findings remain audit observations and do not request approval.

The `decision_model` source is available in v1 and v2. Before enabling enforce
mode, verify that every consumer can decode it. A client that validates
`policy.source` against a closed list containing only `opa` must be updated.
Route on `status` and use a generic policy label when a source is unfamiliar.

For rules that request a human, also verify the replay path. An integration
that requires a signed Writ needs an approval-to-Writ handoff for the exact
operation. A policy-only result cannot supply that Writ. A Relay adapter that
treats every non-approved result as a terminal refusal can stop the tool call
safely, but cannot turn the response into a resumable approval flow. Leave
those human-review rules in shadow until the deployed adapter supports replay.

Human-review reasons use readable wording for the stock screening questions.
For example, `package_installation` returns “Installing software or dependencies
requires human approval.” The exact ID remains in `policy.question_ids`, so an
application can show it once in a separate matched-questions row. Multiple stock
matches share one explanation; custom IDs receive a generic human-review reason
rather than an inferred meaning. This affects presentation only: thresholds,
actions, scores, routing and denial/error wording are unchanged.
