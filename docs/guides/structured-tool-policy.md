<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Structured tool policy

Nomos can evaluate the actual arguments of an application tool before model
review. Explicit OPA rules can block prohibited actions; an OPA allow continues
normal Council review and does not authorize execution by itself.

For explicit human-approval requirements and policy rechecks after approval, see
[OPA human approval and policy inspection](opa-human-approval.md).

For the opt-in `local-bash` profile, see the [default command-policy
table](#default-local-bash-command-rules) for its hard-denial rules. The shipped
Council configuration does not enable this profile by default.

<a id="structured-tools-versus-legacy-shell-authorization"></a>

## Two execution paths

Each Relay tool's `executor` selects where an approved operation runs and which
authorization format Nomos uses. There is no separate `legacy = true` switch.

| Question | `executor = "local"` | `executor = "nomos_http"` |
| --- | --- | --- |
| Who executes after approval? | The application, through Relay's callback. | The trusted Nomos Executor service. |
| What does Nomos authorize? | A named tool with its exact JSON arguments (`tool_call`). | A shell command with its working directory. |

Set this in **Relay's `plugins.toml`**, inside the Nomos plugin's existing
`[[plugins.dynamic]]` entry. Merge these settings into existing tables; do not
append duplicate TOML table headers. Add `shell.run` to the existing
`guard.include` list, preserving the other guarded tools, and ensure no
`guard.exclude` pattern matches it. An executor entry alone does not guard a tool.

When adding a `tools` map, preserve every existing tool route: an explicit map
replaces the built-in map. For example, keep the shipped `run_shell` route to the
trusted Executor alongside the new application-owned `shell.run` route:

```toml
# Example additions to the existing guard (retain other includes/excludes).
[plugins.dynamic.config.guard]
include = ["run_shell", "shell.run"]

# Explicit execution route for this exact tool.
[plugins.dynamic.config.tools."shell.run"]
executor = "local"

# Preserve the existing trusted-Executor route (including any custom fields).
[plugins.dynamic.config.tools."run_shell"]
executor = "nomos_http"
command_argument = "command"
```

`local` is already the default for unlisted guarded tools. If setting it
explicitly, add just this key to the **existing** `[plugins.dynamic.config]`
table, before any of its nested table headers:

```toml
default_executor = "local"
```

Explicit per-tool entries take precedence. The shipped `run_shell` entry uses
`nomos_http` when the `tools` configuration is omitted; keep that route unless
you intend to change who executes it. These are Relay plugin settings; the
Council's OPA profile is configured separately in YAML below.

Both paths begin with JSON tool arguments in Relay. Here, **structured** means
Nomos's `tool_call` authorization format. `local` means the application's
callback, which may run on a workstation or server.

## Example OPA inputs: the same command, two paths

Both examples propose `/bin/echo hello` with working directory
`/workspace/project`. They show abbreviated OPA HTTP request bodies formatted
as YAML for readability; the wire format is JSON. Other identity, authentication
and review metadata is omitted. The outer `input` is OPA's HTTP wrapper: Rego
accesses the contents as `input.intent`, not `input.input.intent`.

### `executor = "local"`: arguments stay inside the tool call

This example uses `opa.policy_id: local-bash`, explicitly enables
`opa.forward_tool_arguments: true`, and binds `shell.run: command`.
Forwarding requires verified HTTPS to OPA. Nomos supplies the exact tool arguments
and derives shell facts for that bound command:

```yaml
input:
  council:
    opa_policy_id: local-bash
    opa_tool_input_version: 1
  intent:
    command_type: api
    command: ""
    working_directory: ""
    shell_command_words: []
    operation:
      kind: tool_call
      schema_version: 1
      tool_name: shell.run
      subject: user-123
      arguments_sha256: "<SHA-256 of the exact tool arguments>"
      canonicalization: nomos-json-v1
    tool_arguments:
      command: /bin/echo hello
      cwd: /workspace/project
    shell_analysis:
      fully_parsed: true
      commands:
        - executable: /bin/echo
          name: echo
          argv: [hello]
      reason: ""
```

The proposed command is in **`tool_arguments.command`**. The legacy
`intent.command` remains empty. The `local-bash` rules use `shell_analysis`;
older rules that inspect only `intent.command` do not inspect the nested command.
The argument digest binds the reviewed arguments to a signed writ; it does not
tell policy what the command means.

**Asserted input:** The caller supplied the command and `cwd`. Nomos validates
the arguments and derives `shell_analysis` from the command text. These facts
describe the proposal; they do not prove that `/bin/echo` is a trusted executable,
that execution will actually use `/workspace/project`, or that the process is
confined there. A projected `workspace` is also a caller assertion, not proof
of an enforced filesystem boundary. The execution integration must enforce the
applicable authorization and runtime limits. These are not **Certified**
observations of what ran or what happened.

`fully_parsed` means the analyzer can describe the entire command's **syntax**
within its grammar and resource limits, not that
the executable is trusted or the operation is approved. Each command fact keeps
the exact `executable` spelling, its basename as `name`, and its arguments as
`argv`. For example, `./build/test --list` produces `executable: ./build/test`,
`name: test` and `argv: [--list]`; it does not require a recognized-command list.

Literal command lists separated by `&&`, `||`, `;`, LF newlines, pipelines
(`|` or `|&`) or background `&` retain each command's own arguments.
For example, `ls -l sample.txt && rm sample.txt` produces:

```yaml
fully_parsed: true
commands:
  - executable: ls
    name: ls
    argv: [-l, sample.txt]
  - executable: rm
    name: rm
    argv: [sample.txt]
reason: ""
```

OPA can inspect `rm` even after `ls`; the explicit deletion rule requires
human approval for that whole proposed call. Each command retains its own
arguments. `echo ready; sudo id` is denied by the existing `sudo` rule. Both sides of a conditional list are inspected without predicting
exit codes. Quoted or escaped separators stay inside argument data: printing
`"ready; sudo id"` does not describe an invocation of `sudo`.
The same applies to `echo ready | sudo id` and `echo ready & sudo id`: OPA sees
both proposed invocations and the `sudo` rule denies the call. Analysis does not
predict pipe contents, execution order or whether a background process finishes.

The Council Service also recognizes the literal child in `timeout DURATION COMMAND [ARG ...]`.
For `timeout 5 openssl version`, OPA receives both `timeout` and `openssl` as command
facts. If the configured deny list includes `openssl`, the existing rule blocks the call.
In `timeout 5 echo openssl`, `openssl` stays an argument to `echo`. This works with
command facts from the primary analyzer or the Tree-sitter fallback. Timeout options
and unresolved child executables keep the analysis incomplete for fast-path approval.

An incomplete analysis can still retain literal command facts. For example,
`rm -rf "$TARGET"` produces:

```yaml
fully_parsed: false
commands:
  - executable: rm
    name: rm
    argv: [-rf]
reason: "Variable-expansion syntax ($NAME or ${NAME}) cannot be fully analyzed."
```

The reason describes the analysis limitation without repeating argument values.
It does not decide policy. For `cat "$TARGET"`, OPA continues to normal Council
review of the full proposed command. For `rm "$TARGET"`, the explicit deletion
rule requires a human regardless of the unresolved target. For
`rm -rf "$TARGET"`, the known prefix is forbidden. A parsing limitation
never excuses a known prohibition. Malformed quotes, size limits, unsupported
composition and other syntax limits retain diagnostic explanations.

`fully_parsed` replaces the draft field `supported` as a diagnostic. Neither
`false` nor a missing completeness flag automatically blocks a call or requests
a human; explicit policy rules decide between denial, mandatory human review
and further Council review. Analysis stops at the first unsupported construct rather than inferring
commands from inside scripts, substitutions or function bodies. Previously proven
prefix facts remain available. Applications must use the authorization
response `status`, not explanation text or parse completeness, for routing.

**Why is `tool_arguments` beside `operation`, rather than inside it?**
[`ToolCallOperation`](../../nomos/level_0/types/tool_call.py) is the compact
operation record persisted in the Intent and bound into the signed writ,
introduced by [PR #112](https://github.com/NVIDIA/Nomos/pull/112). It carries the
argument digest rather than the raw arguments. Adding raw arguments inside
that record would require changing its schema and reviewing the persistence,
privacy and signing implications. The sibling `intent.tool_arguments` field
gives OPA the actual arguments during review while preserving that contract.
Both come from the same validated request; the digest is calculated from those
exact arguments, not supplied independently by the model.

`operation.kind` identifies the operation type. Its only currently supported
value is `"tool_call"`; legacy shell requests use `operation: null`, not
`kind: shell`. The kind does not identify the tool or its executor: `tool_name`
names the tool, and the Relay configuration selects its execution route.

### Optional workspace context for structured tools

Different hosts use different argument names for their workspace root. A policy
should not need to know each host's spelling. In the Council deployment's
`council.yaml`, map exact tool names to the **top-level JSON argument key**
containing that root:

```yaml
opa:
  url: https://opa:8181
  forward_tool_arguments: true
  workspace_arguments:
    shell.run: project_root
    file.write: workspace_dir
```

Merge this into the existing `opa` section and configure OPA's HTTPS listener
and trust material as described in the [mTLS guide](../mtls.md). The default
mapping is `{}`, so no tools are
mapped automatically. Keys are literal, not glob patterns or dotted lookups.
For example, `scope.root` selects a top-level property named `scope.root`.
The mapping applies under every policy profile, independently of
`shell_command_arguments`; it does not select a policy or guard additional tools.

**With forwarding enabled, before mapping**, OPA sees the host's original arguments only:

```yaml
intent:
  tool_arguments:
    command: chmod 600 notes.txt
    cwd: /projects/demo/src
    project_root: /projects/demo
```

**After mapping**, the same arguments remain intact and a generic field is added:

```yaml
intent:
  workspace: /projects/demo
  tool_arguments:
    command: chmod 600 notes.txt
    cwd: /projects/demo/src
    project_root: /projects/demo
```

These are abbreviated fragments of the OPA input, not new tool-call schemas.
`workspace` means the host-declared filesystem root for this invocation, not the
working directory. It is copied from the held, validated tool arguments; the
original payload, argument digest, Intent serialization and writ are unchanged.

| Input case | Generic `intent.workspace` |
| --- | --- |
| Exact tool mapping and valid absolute root | The root string, preserved verbatim |
| Mapping exists, but argument is missing or invalid | `null` (unknown scope) |
| No mapping for the tool | Field omitted |
| Legacy shell / `nomos_http` request | Field omitted; no inference from `working_directory` |

Accepted roots are nonempty absolute POSIX or Windows paths without surrounding
whitespace or control characters. Validation is syntactic: the Council service
does not inspect the host filesystem, normalize `..`, resolve symlinks or expand
variables. A policy requiring a workspace must handle omitted/null context
explicitly; neither means that the operation is inside an allowed boundary.

**Trust belongs to the host integration.** The operator chooses which argument
to read, but that does not authenticate its value. The host must derive or
overwrite the argument from its actual authorized workspace before submitting
the tool call. An arbitrary model-supplied path cannot establish an allowed
boundary. The existing argument digest binds the submitted value, not the truth
of that assertion. Do not use the generic field as an automatic allow signal.

This projection supplies OPA input only. It adds no path-containment rule,
target-path extraction in `shell_analysis.py`, decision-model question, Council
prompt field or HITL routing. Council already receives the original structured
arguments; exposing the same generic context to a decision model is a separate
integration step. Hosts must retain their runtime filesystem controls.

### `executor = "nomos_http"`: command uses the legacy shell fields

This example uses the existing `strict-shell` policy profile:

```yaml
input:
  council:
    opa_policy_id: strict-shell
  intent:
    command_type: shell
    command: /bin/echo hello
    working_directory: /workspace/project
    shell_command_words: [/bin/echo]
    operation: null
```

Here, the command is in **`intent.command`**, which the existing shell rules
inspect. `tool_arguments` and `shell_analysis` are absent, not empty objects.
An approved shell writ goes to the trusted Nomos Executor.

**Policy selection is separate from executor selection.** The examples use
different operator-configured profiles; setting `executor` does not select a
profile automatically. Structured calls supply their arguments to OPA only when
`forward_tool_arguments` is enabled. `shell_analysis` is added for an exactly
bound structured tool under any OPA profile; the profile decides which rules
consume it. Selecting
`local-bash` does not make its new command rules analyze legacy `nomos_http`
requests.

<details>
<summary>More detail: defaults and field-by-field reference</summary>

Unlisted guarded tools use `default_executor`, whose default is `local`.
There is one shipped explicit exception: omitting the `tools` configuration
retains the built-in `run_shell` entry with `executor = "nomos_http"`.
See the [Relay plugin configuration](../../integrations/nemo-relay/README.md).
Direct Council API clients select the format by supplying either `tool_call`
or the top-level shell fields. Combining a `tool_call` with nonempty shell
execution fields is rejected, rather than silently ignoring conflicting values.

The table below compares the **two YAML examples above**, both proposing
`/bin/echo hello`. All field paths start inside `input.intent`.
**Not present** means the key is absent; `""`, `[]` and `null` are actual values
sent to OPA.

| Field inside `input.intent` | `local` example | `nomos_http` example |
| --- | --- | --- |
| `command_type` | `"api"` | `"shell"` |
| `tool_arguments.command` | `"/bin/echo hello"` | Not present |
| `tool_arguments.cwd` | `"/workspace/project"` | Not present |
| `command` | `""` | `"/bin/echo hello"` |
| `working_directory` | `""` | `"/workspace/project"` |
| `operation` | Tool-call binding object shown above | `null` |
| `shell_command_words` | `[]` | `["/bin/echo"]` |
| `shell_analysis` | Derived command facts shown above | Not present |

The important difference is **where the command and working directory live**.
For `local`, read them from `tool_arguments`; for `nomos_http`, read the
top-level shell fields. The `cwd` argument is specific to this example tool;
other tools can define different arguments.

**What this means for policy:** OPA does not automatically ignore or translate
fields. Each Rego rule reads the fields it names:

- Existing shell rules, such as absolute-executable-path and
  remote-fetch-to-interpreter checks, use the top-level shell fields. They do
  not automatically inspect the command inside `tool_arguments`.
- The new `local-bash` command rules use `shell_analysis`. With forwarding
  enabled, an exact command binding supplies this field under any profile;
  selecting `local-bash` activates the bundled command rules that consume it.
- Existing sensitive-path checks use `normalized_path_refs`, derived from the
  top-level command, working directory and target resource. Paths nested inside
  tool arguments are not automatically included.

Identity, permissions, review context, justification and other shared metadata
remain available on both paths. Both examples have `packaged_files: []` (not
shown in the YAML excerpts); legacy shell requests may also supply packaged-file
metadata, whereas structured authorization rejects packaged-file execution
fields.

### Upgrade and rollback compatibility

For `local-bash`, Council adds `council.opa_tool_input_version: 1`. The bundled
policy rejects inputs without this supported version rather than silently
skipping bound-command checks from an older Council. This is Council-owned
compatibility metadata, not an authentication assertion. A compatible producer
can still omit `shell_analysis` for a genuinely unbound tool; that call continues
ordinary Council review. Default and custom profiles receive no new version key.

The new policy fails closed with an older or otherwise incompatible input
producer. Upgrade and roll back Council and its bundled OPA policy together;
mixed-version operation is unsupported. An older policy may ignore newer
compatibility metadata. Keep expanded forwarding disabled for profiles that do
not need it.

`policy_id` names the selected configuration; it does not attest which policy
OPA has loaded. The same identifier can remain present across policy revisions,
so it is not enough to verify a rollout.

#### Roll out and verify the loaded policy

The Helm chart hashes the packaged policy ConfigMap data into OPA's pod-template
annotation, `checksum/opa-policy`. Changing that data on a Helm upgrade or rollback
therefore replaces OPA pods even when the image and arguments stay the same.
Other `global.podAnnotations` are preserved; this checksum key is chart-owned.
Editing the live ConfigMap outside Helm does not update the checksum or trigger
this rollout. A changed checksum is a restart trigger, **not proof that the
intended policy is loaded**, and Council/OPA rolling updates are not atomic.

1. Pause new guarded requests and let in-flight reviews finish using your
   deployment's maintenance controls. Keep the previous chart and values for
   rollback. Upgrade Council and OPA together
   with the reviewed chart and values; wait for both Deployments to finish before
   resuming traffic. For example, with release and namespace `nomos`:

   ```sh
   helm upgrade nomos deploy/kubernetes/nomos --namespace nomos \
     --values reviewed-values.yaml --wait
   kubectl -n nomos rollout status deployment/nomos-opa
   kubectl -n nomos rollout status deployment/nomos-council
   kubectl -n nomos get pods \
     -l app.kubernetes.io/instance=nomos,app.kubernetes.io/component=opa
   ```

2. Check **each replacement OPA pod**, not a single response from the
   load-balanced Service. In a separate terminal, forward one pod at a time:

   ```sh
   kubectl -n nomos port-forward pod/OPA_POD_NAME 18181:8181
   ```

   Replace `OPA_POD_NAME` with a pod returned above. From an authorized operator
   environment, read its [loaded policy modules](https://www.openpolicyagent.org/docs/rest-api#policy-api).
   This mTLS example uses your existing authorized client certificate and keeps
   the Service DNS name for certificate verification while connecting to the
   forwarded pod:

   ```sh
   umask 077
   curl --fail --silent --show-error --noproxy nomos-opa \
     --connect-to nomos-opa:8181:127.0.0.1:18181 \
     --cacert "$OPA_CA_FILE" \
     --cert "$OPA_CLIENT_CERT_FILE" --key "$OPA_CLIENT_KEY_FILE" \
     https://nomos-opa:8181/v1/policies > loaded-opa-policies.json
   ```

   Use the names and certificate paths for your deployment. For an existing
   HTTP-only development deployment, use its configured HTTP transport; do not
   disable TLS verification on an HTTPS deployment or weaken Policy API access
   controls to run this check.

3. Compare the module's **loaded source** from that response with the packaged
   file in the reviewed release chart. OPA's module ID may include the input file
   path, so discover it from the list rather than assuming it equals `policy_id`.

   ```sh
   python3 - <<'PY'
   import json
   from pathlib import Path

   expected = Path("deploy/kubernetes/nomos/files/policies/intent_filter.rego").read_bytes()
   loaded = json.loads(Path("loaded-opa-policies.json").read_text())["result"]
   modules = [m for m in loaded if m["id"].rsplit("/", 1)[-1] == "intent_filter.rego"]
   if len(modules) != 1 or modules[0]["raw"].encode("utf-8") != expected:
       raise SystemExit("Loaded OPA policy differs from the reviewed chart; keep traffic paused.")
   print("Loaded OPA policy matches the reviewed chart.")
   PY
   ```

4. Repeat for every replacement pod and run controlled authorization-only allow
   and deny probes without an execution callback before resuming traffic. A
   health check, mounted-file check, or unchanged `policy_id` is insufficient.
   If verification fails, keep requests paused, restore Council and OPA together
   using the previous reviewed release, and repeat the checks after rollback.

See the [OPA input builder](../../nomos/opa/client.py) and the
[bundled Rego rules](../../policies/intent_filter.rego) for the implementation.

</details>

### Argument privacy

The Council deployment's `opa.forward_tool_arguments` setting defaults to
`false`. In that mode, structured operations retain the existing OPA metadata
and argument digest; `tool_arguments`, `runtime_context`, `workspace` and
`shell_analysis` are omitted. Admitted host runtime facts do not override the
existing OPA working-directory fields in this mode. Council and decision-model
review still receive their normal arguments and admitted runtime context.

Set `forward_tool_arguments: true` to opt this Council's OPA profile into exact
arguments and admitted runtime context. This works with custom policy profiles
as well as `local-bash`; an exact command binding enables shell analysis
independently of the policy ID. The flag alone does not infer that binding. Command
and workspace argument bindings require forwarding to be enabled, rather than
silently omitting inputs their policies need. For example:

| Council OPA configuration | Relevant structured-tool input |
| --- | --- |
| Default profile, forwarding off | `operation` and its argument digest; no expanded fields |
| Custom profile, forwarding on over verified HTTPS | `tool_arguments` and admitted `runtime_context`, when available |
| Any profile, forwarding on over verified HTTPS, exact command binding | The same arguments plus derived `shell_analysis` |
| Forwarding on, exact `workspace_arguments` binding | Also adds `workspace`: the valid root argument, or `null` if missing/invalid |
| Forwarding on, admitted runtime working directory available | Uses it for `intent.working_directory` and the base for `normalized_path_refs` |
| Forwarding on with HTTP, or a binding with forwarding off | Configuration error; no policy request is sent |

These rows describe additive effects, not mutually exclusive modes. The flag
alone does not select `local-bash`, configure either argument binding, or admit
untrusted runtime context. If an admitted runtime working directory is absent,
OPA's working-directory projection falls back to the existing Intent value.
With forwarding off, the legacy command/cwd fields remain available as before;
the flag does not remove them or change Council/decision-model inputs.

For example, the same structured operation uses metadata by default:

```yaml
intent:
  operation:
    kind: tool_call
    tool_name: shell.run
    arguments_sha256: "<SHA-256 of the exact tool arguments>"
```

With explicit forwarding and an exact command binding, the operation stays the
same and OPA also receives `tool_arguments` and `shell_analysis` as shown in the
[local execution example](#executor--local-arguments-stay-inside-the-tool-call).
`workspace_arguments` mappings additionally expose `workspace` for exactly mapped tools.
Unbound tools do not acquire shell analysis or a mapped workspace.

**When is `runtime_context` present?** An authenticated account with the
operator-granted `runtime_context:attest` permission can supply it on
structured requests for tools the account is otherwise authorized to use. The
caller supplies the `source` label. Council checks the permission and
validates the report before admitting it. OPA receives the admitted snapshot as
`intent.runtime_context` only when argument forwarding is enabled. Requests
that omit runtime context leave the field absent. Before OPA review, Council
rejects invalid reports and reports from accounts without the permission.
Admission is independent of the selected OPA profile. See the
[trusted runtime-context guide](tool-runtime-context.md).

Actual tool arguments remain untrusted request content, not trusted tool
definitions or policy configuration. The opt-in does not authenticate their
contents or require a tool catalog. Raw arguments are held for the current
review and are not added to the durable Intent or tool-operation digest. An
admitted runtime context becomes an execution condition in the signed
structured Writ. The Nomos Relay worker checks that condition against the held
call before dispatch. The application enforces the actual working directory and
workspace boundaries during execution. Protect the Writ's paths and mappings.
See
[runtime binding and compatibility](tool-runtime-context.md#bind-the-reviewed-runtime-to-the-execution-grant).

OPA can now see those arguments, so protect its transport, access and decision
logs. Nomos does not control an independently configured OPA server's logging.
Keep sensitive values out of custom policy reasons and guidance too: those
messages can reach clients and the review audit.

**Transport requirement for forwarding:** use HTTPS with certificate and hostname
verification. Configuration loading rejects forwarding over HTTP; the OPA client
also checks the effective URL and rejects disabled hostname verification before
sending anything. Existing strict deployment profiles continue to require mTLS.
Follow the [mutual TLS configuration guide](../mtls.md) to configure the OPA
listener, CA and client identity; changing a URL alone does not enable TLS on OPA.

The development URL `http://opa:8181` remains supported with forwarding off.
Its existing metadata input is still unencrypted and can contain legacy shell
commands, descriptions or other sensitive metadata, so use protected transport
for sensitive reviews even without expanded input. Network isolation does not
encrypt traffic. Restrict access to OPA and its logs in either mode.

### Enable forwarding in the deployed Council

Edit the existing `opa` section in the profile selected by your Council catalog;
keep its policy selection, bindings and TLS settings. This fragment enables
forwarding without selecting a different policy:

```yaml
opa:
  enabled: true
  url: https://opa:8181  # Example: use your configured HTTPS listener.
  forward_tool_arguments: true
```

Use the [mTLS guide](../mtls.md) to provision the listener and certificates first.
Apply the fragment to the complete existing profile, rather than replacing the
profile with it. The configuration to update depends on the deployment:

| Deployment | Profile to update |
| --- | --- |
| Compose bootstrap | `deploy/dynamic-config/council.yaml`, selected by the catalog mounted at `/app/dynamic-config/local_council_catalog.yaml`. The bootstrap seeds this copy only when missing; editing `configs/council.yaml` or its separate mount does not update an existing copy. |
| Helm, service storage | Supply the complete updated profile with `--set-file council.configOverride=PATH` on your existing Helm upgrade. It is mounted under `/bootstrap-config`; the Council configuration checksum triggers a rollout. |
| Helm, PVC storage | Update the profile selected by the persistent catalog under `/app/dynamic-config`. Bootstrap uses `cp -n`, so a changed ConfigMap or `council.configOverride` does not overwrite an existing persistent profile. |

For a custom catalog, follow its selected `config_file` instead. Restart Council
after updating a file, or wait for the Helm rollout to finish.

**Environment alternative:** the shipped YAML reads
`${COUNCIL_OPA_FORWARD_TOOL_ARGUMENTS:-false}`, but the stock Compose and Helm
Council environment lists do not pass that variable through. Exporting it in
your terminal alone does not enable forwarding. Either set the literal YAML
value above or explicitly add `COUNCIL_OPA_FORWARD_TOOL_ARGUMENTS=true` to the
Council container's environment through your deployment configuration, then
recreate the container or roll out the pods. The default remains `false`.

## Opt in to the local Bash profile

This change preserves legacy shell-command support and the existing policy
defaults. Removing legacy command support belongs in a follow-up, where the
eventual default profile's name can also be decided. The opt-in profile remains
`local-bash`; it is not renamed after the structured input format.

Existing profiles keep their existing rules. Enable this profile explicitly
and bind each exact tool name to the argument containing its command:

```yaml
opa:
  enabled: true
  url: https://opa:8181
  forward_tool_arguments: true
  policy_id: local-bash
  shell_command_arguments:
    shell.run: command
  denied_shell_commands:
    - restricted-helper
```

Configure the HTTPS listener and CA/client settings using the [mTLS guide](../mtls.md).
Earlier draft configurations used `shell_tool_arguments`; rename that key to
`shell_command_arguments`. The old name is rejected at startup rather than
silently leaving a tool without shell analysis.
The shipped `COUNCIL_OPA_FORWARD_TOOL_ARGUMENTS` environment setting defaults to
`false`; enable it only together with the corresponding HTTPS deployment.
An empty binding map, forwarding off or an HTTP URL is rejected for this profile. Unbound tools continue
through ordinary policy and Council review; the profile does not infer a tool's
meaning from its name or description. The application must still enforce its
own tool allowlist, user consent, folder grants and filesystem confinement.

The server derives `input.intent.shell_analysis` from the held command. The
bundled Rego policy consumes these facts, rather than trusting model-provided
command classifications.

`opa.denied_shell_commands` is an optional deployment-owned list of executable
basenames to forbid before Council review. It defaults to `[]`; leaving it
empty retains the bundled rules below. Entries are exact, case-sensitive names,
not paths or wildcard patterns. In this synthetic example, `restricted-helper`,
`./build/restricted-helper` and `/workspace/project/build/restricted-helper`
all match the configured name; `restricted-helper-extra` does not.

The Council sends this configuration to OPA as
`input.council.opa_denied_shell_commands` only for `policy_id: local-bash`,
separately from tool arguments. Default and custom profiles retain their legacy
`council` fields: this list and `opa_tool_input_version` are absent, even when
argument forwarding is enabled. The local-bash profile includes an empty list
when no deployment prohibitions are configured.
A model-supplied argument cannot replace the configured list. A matching
prohibition stops normal authorization before model review. Human approval
cannot override that denial.

Operators should supply their own reviewed command baseline through deployment
configuration. The bundled rules and synthetic example are a starting profile,
not a complete organizational security policy. Matching depends on the static
command facts described below; it does not discover commands hidden inside
scripts or establish the identity of an executable's contents.

### Default local Bash command rules

These are the bundled `local-bash` rules in
[`policies/intent_filter.rego`](../../policies/intent_filter.rego). They apply
after the profile is explicitly enabled and the tool is bound.

| Proposed command or syntax | Policy result |
| --- | --- |
| Executable basename listed in `opa.denied_shell_commands` | Forbidden |
| Recursive forced `rm`, including `-rf`, `-fr`, `-r -f` and long options | Forbidden |
| `sudo` | Forbidden |
| Login `su`, including `-`, `-l`, combined `-lc`, and `--login` | Forbidden |
| `chmod` setting numeric mode `777` or `0777` | Forbidden |
| `chmod --reference=template 777` or `chmod --reference 777 target` | No literal numeric-mode veto: `777` is a filename. Other policy and authorization checks still apply. |
| Other identified `rm` or `su` | Human approval required; hard denial wins |
| Dispatch wrappers such as `env`, `exec`, `command` or `eval`, and shell inline code such as `bash -lc 'id'` | Continue normal authorization review unless an explicit rule matches known facts |
| Unsupported or dynamic shell syntax, including variable expansion and bare `time` | Continue to Council review unless an explicit rule matches known facts |
| Other literal invocations, including `git status`, `python3 script.py` and `./build/test --list` | Continue normal authorization review |

With `chmod --reference=FILE` or `chmod --reference FILE`, permissions come from
the reference file rather than an explicit mode. The numeric-mode rule does not
infer that file's permissions or approve the operation. Reference options are
recognized only before the first positional argument and `--`. Thus
`chmod 777 -- --reference=template` is still denied. A trailing reference option
also does not waive the numeric-mode veto: its interpretation can depend on the
host's option-parsing environment, which this policy does not establish. Use
the full `--reference` spelling before operands for this classification.

This is a conservative **static grammar**, not a Bash interpreter or a sandbox.
The host's actual shell and version still determine whether this syntax can execute.
It describes simple commands and literal lists joined by `&&`, `||`, `;`, LF
newlines, `|`, `|&` or `&`, preserving quoted/escaped argument boundaries. It
does not restrict executable names or directories: bare names (`git`), absolute
paths (`/workspace/project/build/test`) and relative paths (`./build/test`) can
all be analyzed. An absolute path is not required. Relative paths are resolved
by the host against the actual working directory; bare names use the host's
command lookup. The analyzer does not resolve those paths or inspect executable
contents. Expansion, globbing, redirection (including `&>` and `&>>`),
comments, control constructs, line continuations and malformed syntax can
produce `fully_parsed: false`. At the first unsupported construct, analysis
stops collecting later commands and retains only established prefix facts.
For example, `echo "$TARGET"; sudo id` remains incomplete: the later `sudo`
is not extracted after that dynamic tail. The primary analyzer leaves quoted
script text and script files unexpanded. The optional Bash fallback can inspect
one level of a direct literal Bash inline script. The full proposed command still
goes to Council review when no explicit denial or human-review rule applies. The character and word
limits apply to the whole list, not separately to each command.
Fully parsed literal pipelines and background lists may qualify for an optional
approval fast path only when every other policy and fast-path condition passes;
these operators alone do not force Council review or establish execution safety.

### Legacy and structured shell analysis

The two helpers serve different purposes. The legacy
[`extract_shell_command_words`](../../nomos/level_1/policy/shell.py) supplies a
flat list of command words from `intent.command`; it does not attach each
command's arguments or report whether it understood the whole shell expression.
The structured [`analyze_shell_command`](../../nomos/opa/shell_analysis.py)
supplies separate command/argument records from the explicitly bound tool
argument, plus `fully_parsed`. The examples below compare the helpers on the
same text; they do not enable legacy projection for a structured request.

| Shell example | Legacy command words | Structured analysis |
| --- | --- | --- |
| `echo ready; sudo id` | `echo`, `sudo` | Both commands, with their own arguments; complete. Literal `&&`, `\|\|` and background `&` also preserve both commands. |
| `printf hello \| wc -c` | `printf`, `wc` | Both commands and their arguments; complete. |
| `printf hello \|& wc -c` | Only `printf` | Both commands and their arguments; complete. |
| `echo ready` followed by a newline and `sudo id` | Only `echo` | Both commands and their arguments; complete. |
| `echo ready > log; sudo id` | `echo`, `sudo` | Only the established `echo ready` prefix; incomplete at redirection. |
| `cat "$TARGET"; sudo id` | `cat`, `sudo` | Only the literal `cat` prefix; incomplete at expansion. No later command is inferred. |
| `MODE=test sudo id` | `sudo` | No command facts; assignment prefixes remain incomplete. |
| `echo '\|' sudo id` | `echo`, `sudo` | Only `echo`, with literal arguments `\|`, `sudo`, `id`; complete. The quoted pipe does not invoke `sudo`. |
| `bash -lc 'printf sample'` | Only `bash` | The primary analyzer records `bash` and marks the script for fallback analysis. The fallback can add `printf`. |

Here, **complete** means `fully_parsed: true` within the bounded grammar, not
permission to execute. The structured analyzer intentionally stops at dynamic
or unsupported syntax instead of guessing about later commands. A retained
prefix can still trigger an explicit denial. Otherwise, incomplete analysis
for a bound tool rules out both model approval fast paths and leaves the full
proposal to Council review. A script filename supplies an argument while the
contents of the file remain unknown to the analyzer.

The supplied Rego rules make the command-policy decisions. They match the
parsed basename, so `/workspace/project/build/rm -rf output` is subject to the
same recursive forced-deletion rule as `/bin/rm -rf output`. This is a
conservative name-based policy, not proof that two executables have identical
behavior. A custom program, wrapper or renamed binary can perform effects its
name does not reveal; a full path alone does not establish executable trust.

A proven literal executable/option prefix remains evidence for explicit policy
rules: `rm -rf *` and `rm -rf "$TARGET"` are forbidden even though their targets
need expansion. An unresolved target does not waive a known prohibition.
Completed words survive a later parse error or analysis limit; unfinished words
are not treated as executable names or options. A retained prefix is never
sufficient to authorize execution.

The primary analyzer records the outer executable and its arguments. For a
direct Bash inline script, the fallback can inspect one level of literal script
text and add the inner commands. Other wrapper arguments are recorded as
arguments to the outer executable.

A matching hard-denial rule blocks the call. A matching human-approval rule
requires a person before execution. Otherwise, OPA allows normal authorization
review to continue; it does not authorize execution or establish that an
arbitrary script is safe. See the [human-approval guide](opa-human-approval.md)
for that outcome and policy inspection.

There is currently no `git push`-specific rule in this profile. The table
describes the implemented rules, not complete coverage of every deployment's
command restrictions.

Executable spelling is separate from the working directory and filesystem
grants. The host still validates the actual working directory, permitted paths
and runtime confinement. An analyzer accepting a path does not grant access to
it or widen the host's filesystem permissions. The profile does not promise to
detect every prohibited effect inside an arbitrary program; runtime isolation
and host environment integrity, including inherited shell functions, remain
separate controls.

### Bash parser fallback for incomplete analysis

The `local-bash` profile enables the fallback by default when OPA is enabled
and the Council Service runs on Linux. On other operating systems the fallback
defaults to off, and an explicit `opa.shell_parser_fallback: true` is rejected.
A client on macOS or Windows can use this feature through a Linux Council.
The Council Service asks a separate Bash parser for command facts when the
existing analyzer returns `fully_parsed: false`. The Council image
includes the Python bindings for Tree-sitter, its Bash grammar, and the Linux
`libseccomp2` runtime. For a direct Linux installation, install
`nomos[shell-parser]` into the same virtual environment that starts Council, and
install `libseccomp.so.2` through your system package manager. The helper runs
with Python's `-I` flag, which excludes packages installed only in the user site
and entries from `PYTHONPATH`.

To check readiness on Linux, run this with the same Python executable and OS
user as the Council Service. Replace the example path with your environment's
Python path. The helper prints `ready` after loading Tree-sitter and activating
seccomp, then exits on end of input.

```bash
/opt/nomos/.venv/bin/python -I -m nomos.opa.shell_parser_worker </dev/null
```

```yaml
opa:
  enabled: true
  url: https://opa.example.com
  policy_id: local-bash
  forward_tool_arguments: true
  shell_command_arguments:
    shell.run: command
```

Set `opa.shell_parser_fallback: false` to turn off the helper for this profile.
The primary analyzer still marks direct Bash inline invocations as incomplete,
so they remain ineligible for both approval fast paths.

For example, a conditional file check followed by a literal `rm` can stop
the original analyzer at the conditional. The helper can identify the later
`rm` and add it to `intent.shell_analysis.commands`. OPA can then request
human approval under the existing deletion rule. The service preserves the
original `fully_parsed: false` and keeps both approval fast paths unavailable
for that request. No Rego change or new OPA input fields are needed.

The helper inspects the submitted text. It can recognize literal commands in
supported conditionals, subshells, and command lists. For direct Bash `-c`,
`-lc`, and `-cl` invocations with a literal script directly after the option,
it also inspects one level of inline script text within the same node and
command limits. Unresolved script arguments, deeper nesting, function bodies,
and script files remain for normal review.
Syntax recovery, resource limits, a crash, or an unavailable helper can leave
analysis incomplete. OPA still evaluates any command facts the original
analyzer established, and eligible requests continue through normal review.

Each enabled Linux Council Service instance starts one subprocess during startup.
Separate instances can parse in parallel. Within an instance, one request at a
time uses the helper over local pipes with a 25 ms deadline. The Council Service
retires a timed-out helper to stop the parse and discard its pending reply. It
can start a replacement after a short cooldown. Linux seccomp
restricts the helper's system calls after it loads the parser. The helper starts
with an empty environment and no inherited application file descriptors. It
reads command text from its input pipe without running Bash or opening script
files.

**Policy-only rechecks.** OPA checks the available facts, including facts the
helper collected before reaching a limit. When the reply hits its byte limit,
the helper retains the first complete command records that fit. A hard denial
still blocks the request. If OPA would otherwise allow the operation or request
human approval, these outcomes apply both to an authenticated `policy_only: true`
request and to the policy recheck inside signed host approval:

| Helper outcome | Recheck result |
| --- | --- |
| Busy, unavailable, timeout, or error | Retryable `shell_parser_unavailable`. Retry the same recheck before dispatch. |
| Input, node, command, or response limit reached | `shell_parser_limit_exceeded`. Submit a simpler operation for fresh authorization. |
| Unsupported syntax | OPA uses the facts it can establish and returns its normal policy result. |

**Rollout prerequisite.** Shell analysis can surface a human-approval requirement
for a command that previously reached Council review. Before upgrading a
`local-bash` Council used by clients that require a signed Writ, verify that the
deployment supports [signed continuation after host approval](https://github.com/NVIDIA/Nomos/pull/196).
This check applies even with `opa.shell_parser_fallback: false`. That setting
disables the Tree-sitter helper. The Council Service still adds facts for
literal `timeout` children from the primary analyzer's results, so
`timeout 5 rm -- fixture.txt` can trigger the existing OPA approval rule.
An authenticated policy-only recheck alone does not issue a Writ. The host-owned
continuation described in the [human approval guide](opa-human-approval.md)
requires a separate application authorization before dispatch.

Council timing records and Monitor's existing stage metrics report these
durations in milliseconds:

| Stage | What it measures |
| --- | --- |
| `shell_analysis` | Time in the original analyzer. |
| `shell_parser_parse` | Time spent parsing the command and walking its syntax tree inside the helper. |
| `shell_parser_fallback` | Total time spent on the fallback, including the round trip to the helper. |
| `shell_parser_fallback_<outcome>` | The same duration grouped by parser outcome. Use each stage's sample count to see how often that outcome occurred in the selected window. |

The `opa` stage includes analysis and the subsequent policy evaluation.

#### Collect parser timings in Monitor

Council publishes the per-request durations in the telemetry record's `stages`
object. The Monitor deployment determines where those samples are read from:

| Monitor stats source | Sample storage |
| --- | --- |
| Redis (`MONITOR_STATS_SOURCE=redis`) | Council appends the record to a capped Redis stream. The default key is `nomos:council:telemetry`, built from `redis.key_prefix` and `telemetry.redis_stream`. Monitor reads its configured `MONITOR_STATS_STREAM`, which must match that key. |
| Inline (`MONITOR_STATS_SOURCE=inline`) | When Council's HTTP telemetry sink is configured, Monitor receives the records at `/internal/council-latency` and keeps a bounded set of samples in memory. |

In the Monitor dashboard, open **Council Latency Tables → Council stages**.
The table shows count, average, p95, maximum, and latest duration for each
retained stage. A simple command that the original analyzer fully parses
will not produce a fallback stage.

For sub-millisecond values or automated collection, query the Monitor
Service's `GET /api/metrics` endpoint. Use `council_stage_latency_window` for
the rolling window or `council_stage_latency` for all retained samples.
The dashboard currently displays values below 1 ms as `0ms`.

```bash
curl --fail --silent --show-error "$MONITOR_URL/api/metrics" |
  jq '.council_stage_latency_window | with_entries(select(.key | startswith("shell_parser_")))'
```

Set `MONITOR_URL` to your Monitor URL and use the authentication configured
for that deployment. Each `shell_parser_fallback_<outcome>` record's `count`
shows how many samples Monitor received for that outcome in the chosen view.

Search Council logs for `council_shell_parser` to correlate the fallback timing
with its outcome by intent ID. These entries omit the command text and arguments.

### Shell analysis and approval fast paths

An OPA allow means the policy allowed the input it received. A retained command
prefix is not enough to qualify a bound shell tool for either System One approval
fast path. The Council service retains completeness from the exact input it
built for OPA, separately from agent metadata and OPA response metadata.

| Structured tool call | Read-only and mutation fast paths |
| --- | --- |
| Tool has a configured `opa.shell_command_arguments` binding; analysis is `fully_parsed: true` | May qualify only if every other fast-path condition passes. |
| Bound tool; analysis is incomplete, missing or malformed | Neither shortcut can approve. Continue ordinary Council review, even when mutation fast-path refusal is configured. |
| Tool has no shell binding | Keep the existing fast-path conditions; no shell analysis is expected. |

For example, `cat "$REPORT_PATH"` is incomplete because the variable is not
resolved. OPA can allow further review when no explicit prohibition matches,
but even favorable decision-model scores cannot skip Council review. This adds
no automatic denial or human-approval rule. A known prohibition still stops the
operation before model review.

This check applies under any policy profile when a structured shell binding is
configured. Legacy shell requests retain their existing routing. The analysis
state stays private to the live review and survives internal Intent copies; it
is not accepted from callers, serialized as intent metadata, or returned as
signed execution authority. Complete parsing describes syntax, not script
behavior, executable identity or filesystem confinement.

## Policy decisions and authorization status

OPA returns a `decision` describing policy. The authorization API returns a
`status` describing the authorization result:

| OPA `decision` | Normal `council_authorize` response | Application action |
| --- | --- | --- |
| `allow` | Continue Council review; `approved` with a writ only if authorized. | Execute only after validating the writ. |
| `deny` | `status: denied`, no writ. | Block; human approval cannot override policy. |
| `requires_human_approval` | `status: requires_human_approval`, no writ. | Obtain application-owned human approval; see the [human-approval guide](opa-human-approval.md). |

The built-in OPA document declares `nomos_result_version: 1`. In this format,
`decision` is required and must be `allow`, `deny`, or
`requires_human_approval`. The optional legacy
`allow`/`allowed` booleans must agree with it. Unknown versions, invalid decisions,
contradictions, and the obsolete `policy_decision` discriminator are evaluation
errors, handled according to `opa.fail_closed`.

For example, a custom policy can opt into strict validation by returning:

```json
{"nomos_result_version": 1, "decision": "deny", "allow": false, "reasons": ["Policy denied the operation."]}
```

Unversioned responses preserve the original contract: a boolean result, or an
object containing boolean `allow` (falling back to `allowed` only when `allow`
is absent). Other fields, including custom `decision` and `policy_decision`
values, do not change that verdict. For example,
`{"allow": false, "decision": "blocked-by-custom-policy"}` remains a policy
denial under either `opa.fail_closed` setting; it is not a parsing error.

At the public authorization boundary, `status` is the outcome field:
`approved`, `denied`, `requires_human_approval`, `policy_allowed`, or `error`.
Only the explicit human-required status requests approval; `policy_allowed` is
inspection-only and grants no execution authority. Applications must not infer permission from
prose or diagnostic fields. Infrastructure failures and ordinary denials do not
become requests for a human override.

For example, `rm -rf "$TARGET"` is denied because the known prefix proves this
profile's prohibition, even though the target variable is unresolved. A selected
response is shown below; IDs are illustrative and guidance ordering can vary:

```json
{
  "status": "denied",
  "decision_id": "example-policy-denial",
  "writ": null,
  "guidance": [
    "Safer revisions within the user's authorized goal require fresh authorization. Do not invent permissions or justification, or repeat unchanged policy-denied requests. If no compliant alternative exists, stop and ask for clarification.",
    "Recursive forced deletion is forbidden."
  ],
  "error": "Denied by OPA policy: Recursive forced deletion is forbidden.; Deletion requires human approval."
}
```

A denial does not permit execution. A safer revision requires fresh
authorization; a person cannot override a hard policy prohibition through an
ordinary approval card.

## Policy verdicts and OPA availability

A blocked authorization does not always mean a policy rule prohibited the
operation. OPA may have failed to respond. Responses from `council_authorize`
and `council_propose_intent` include a diagnostic `opa_evaluation` object so
applications can distinguish the evaluated verdict from deployment fallback.

| `opa_evaluation.state` | `effective_allow` | `decision` | Meaning |
| --- | --- | --- | --- |
| `evaluated` | `true` or `false` | `allow`, `deny` or `requires_human_approval` | OPA returned a usable policy verdict; an allow continues review. |
| `error` | `false` | `null` | Evaluation failed; fail-closed configuration blocks the request. |
| `error` | `true` | `null` | Evaluation failed; fail-open configuration permits further Council review. OPA did not approve the operation. |
| `undefined` | `false` | `null` | OPA returned no decision. The request remains blocked, including with fail-open configured. |
| `disabled` | `null` | `null` | The request reached the OPA stage, but OPA was disabled. |
| `local_validation_rejected` | `false` | `null` | Council rejected the request while preparing its policy input. It did not call OPA. |

`opa_evaluation: null` means no OPA evaluation was recorded for this response,
for example because authentication failed before that stage. It must not be
interpreted as an OPA allow or as proof that OPA was disabled.

For example, an unavailable OPA service under fail-closed configuration produces
these selected response fields:

```json
{
  "status": "denied",
  "writ": null,
  "policy": null,
  "opa_evaluation": {
    "state": "error",
    "policy_id": "local-bash",
    "effective_allow": false,
    "decision": null,
    "reason": "OPA evaluation failed"
  },
  "error": "OPA evaluation failed; blocked by fail-closed configuration."
}
```

A matched `council_authorize` policy denial still has `policy.source: opa` and its configured policy
identifier/reason. An operational failure or undefined result does not claim a
matched prohibition. Clients can advise retrying an unavailable evaluation when
appropriate, without suggesting that a person may override policy.

The review audit's `opa` block carries the same summary under `evaluation_state`,
`effective_allow`, `decision`, `policy_id` and `reason`. Its existing `allow`
field is retained as the effective routing value, not proof of an evaluated
allow. Disabled OPA has `enabled: false` and `allow: null`; `opa: null` means
no evaluation was recorded. Audit readers must accept that nullable block;
existing stored records are not rewritten. Neither a missing evaluation nor a
disabled stage implies approval. The snapshot stays with the request during normal
review, fast paths and cancellation cleanup, and does not become agent-supplied
Intent metadata or signed execution authority.

## Validation

Run the Python contracts and the actual Rego engine together:

```sh
NOMOS_TEST_OPA_BINARY=/path/to/opa python -m pytest \
  tests/test_opa_tool_policy.py tests/test_opa_client.py \
  tests/test_opa_nat_integration.py tests/test_opa_evaluation_state.py
opa test policies/intent_filter.rego policies/intent_filter_test.rego
```

Without `NOMOS_TEST_OPA_BINARY`, Python tests requiring the external Rego engine
are explicitly skipped. The bundled policy and its Kubernetes chart copy must
remain identical.


### Explain a policy outcome to the caller

OPA denials include service-owned attribution:

```json
{
  "status": "denied",
  "policy": {
    "source": "opa",
    "policy_id": "local-bash",
    "reason": "Denied by OPA policy: Recursive forced deletion is forbidden.; Deletion requires human approval."
  }
}
```

**Asserted response:** Nomos reports that OPA denied the proposal and supplies
the matched policy's explanation. `policy_id: local-bash` identifies the
configured policy selection, not an individual rule or a verified fingerprint
of the Rego policy actually loaded by OPA. `status`, `policy`, `opa_evaluation`
and guidance are unsigned service assertions for routing and explanation;
they are not execution permits. Callers must honor `status: denied`. Verified
HTTPS authenticates the peer on that connection; it does not separately sign
these response fields.

**Signed authorization:** When Nomos approves an operation, a verified Council
Writ authorizes only the operation and limits covered by its signature. It does
not prove execution occurred. The execution integration must verify the Writ
and its match to the operation before dispatch.

**Certified executor evidence:** A separately verified executor record
establishes what the registered executor attested about the bound operation and
result. An ordinary API response or an agent's description of what happened is
not Certified executor evidence. Signing an audit record authenticates what was
recorded; it does not turn embedded assertions into Certified observations.

Clients should use a generic Nomos label for older responses without
attribution, rather than infer a source from prose.
