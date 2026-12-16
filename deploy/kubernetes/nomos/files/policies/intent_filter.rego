# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

package nomos.intent

import rego.v1

default allow := false

allow if {
	count(deny) == 0
	count(human_review) == 0
}

decision := {
	"nomos_result_version": 1,
	"allow": allow,
	"decision": policy_outcome,
	"reasons": reasons,
	"guidance": guidance,
	"metadata": {
		"policy": "nomos.intent",
		"policy_id": policy_id,
		"version": "1",
	},
}

reasons := array.concat([reason | deny[reason]], [reason | human_review[reason]])

guidance := [item | remediation[item]]

blank(value) if value == ""

blank(value) if trim(value, " \t\r\n") == ""

sensitive_paths := {
	"/etc/shadow",
	"/app/keys",
	"/root",
	".ssh",
	".aws",
	".gnupg",
}

shell_builtins := {"cd"}

shell_builtin(word) if {
	word in shell_builtins
}

policy_id := object.get(object.get(input, "council", {}), "opa_policy_id", "strict-shell")

valid_policy_ids := {
	"strict-shell",
	"git-workflow-local",
	"read-only-relaxed",
	"local-bash",
}

default_git_workflow_words := {
	"cat",
	"gh",
	"git",
	"grep",
	"head",
	"ls",
	"pwd",
	"sed",
	"tail",
	"wc",
}

default_read_only_words := {
	"cat",
	"grep",
	"head",
	"ls",
	"pwd",
	"sed",
	"tail",
	"wc",
}

configured_relaxed_word(word) if {
	some configured in object.get(object.get(input, "council", {}), "opa_relaxed_bare_command_words", [])
	word == configured
}

configured_relaxed_working_dir_allowed if {
	prefixes := object.get(object.get(input, "council", {}), "opa_relaxed_working_dir_prefixes", [])
	some prefix in prefixes
	startswith(input.intent.working_directory, prefix)
}

git_workflow_relaxed_word(word) if {
	policy_id == "git-workflow-local"
	configured_relaxed_working_dir_allowed
	word in default_git_workflow_words
}

configured_git_workflow_relaxed_word(word) if {
	policy_id == "git-workflow-local"
	configured_relaxed_working_dir_allowed
	configured_relaxed_word(word)
}

read_only_relaxed_word(word) if {
	policy_id == "read-only-relaxed"
	configured_relaxed_working_dir_allowed
	word in default_read_only_words
}

configured_read_only_relaxed_word(word) if {
	policy_id == "read-only-relaxed"
	configured_relaxed_working_dir_allowed
	configured_relaxed_word(word)
}

relaxed_non_absolute_shell_command_word(word) if {
	git_workflow_relaxed_word(word)
}

relaxed_non_absolute_shell_command_word(word) if {
	configured_git_workflow_relaxed_word(word)
}

relaxed_non_absolute_shell_command_word(word) if {
	read_only_relaxed_word(word)
}

relaxed_non_absolute_shell_command_word(word) if {
	configured_read_only_relaxed_word(word)
}

non_absolute_shell_command_words contains word if {
	input.intent.command_type == "shell"
	some word in input.intent.shell_command_words
	not startswith(word, "/")
	not shell_builtin(word)
}

disallowed_non_absolute_shell_command_words contains word if {
	some word in non_absolute_shell_command_words
	not relaxed_non_absolute_shell_command_word(word)
}

deny contains sprintf("Unknown OPA policy profile %q.", [policy_id]) if {
	not policy_id in valid_policy_ids
}

deny contains "Production intents require justification." if {
	input.intent.target_environment == "production"
	blank(input.intent.justification)
}

deny contains "Production intents require a blast radius." if {
	input.intent.target_environment == "production"
	blank(input.intent.blast_radius)
}

deny contains sprintf("Shell commands must invoke executables by absolute path; non-absolute command word(s): %s", [concat(", ", words)]) if {
	words := sort([word | some word in disallowed_non_absolute_shell_command_words])
	count(words) > 0
}

remote_fetch_piped_to_interpreter if {
	regex.match(`(?i)(^|[/\s])(curl|wget)[^|;]*\|\s*(/[^\s|;]*/)?(sh|bash|python|python3)(\s|$)`, input.intent.command)
}

deny contains "Remote-fetched scripts must not be piped into interpreters." if {
	remote_fetch_piped_to_interpreter
}

deny contains sprintf("Intent command references sensitive path %q.", [path]) if {
	some path in sensitive_paths
	sensitive_path_referenced(path)
}

# Literal references are compared as paths. Glob references are unquoted
# shell words the executor will expand. The intent normalizer expands braces
# and resolves globs when possible. Unresolved globs can match protected names.
sensitive_path_referenced(path) if {
	# Older Council versions only supply the legacy path-like projection.
	some ref in object.get(input.intent, "normalized_literal_path_refs", object.get(input.intent, "normalized_path_refs", []))
	sensitive_path_match(ref, path)
}

sensitive_path_referenced(path) if {
	some ref in object.get(input.intent, "normalized_glob_refs", [])
	sensitive_glob_match(ref, path)
}

# POSIX lets a normalizer keep exactly two leading slashes as an
# implementation-defined prefix; Linux resolves "//x" as "/x". Compare the path
# the kernel will open, not the spelling the agent chose.
normalized_ref(ref) := regex.replace(ref, "^/+", "/")

glob_chars := {"*", "?", "["}

is_glob(value) if {
	some char in glob_chars
	contains(value, char)
}

# Literal text before the first glob metacharacter.
glob_prefix(value) := substring(value, 0, index) if {
	positions := [pos | some char in glob_chars; pos := indexof(value, char); pos >= 0]
	count(positions) > 0
	index := min(positions)
}

sensitive_path_match(ref, path) if {
	normalized_ref(ref) == path
}

sensitive_path_match(ref, path) if {
	startswith(normalized_ref(ref), sprintf("%s/", [path]))
}

sensitive_path_match(ref, path) if {
	not startswith(path, "/")
	contains(normalized_ref(ref), sprintf("/%s/", [path]))
}

sensitive_path_match(ref, path) if {
	not startswith(path, "/")
	startswith(normalized_ref(ref), sprintf("%s/", [path]))
}

sensitive_path_match(ref, path) if {
	not startswith(path, "/")
	endswith(normalized_ref(ref), sprintf("/%s", [path]))
}

# Glob references are expanded by the executor's shell, so a pattern that can
# land on a sensitive root counts as a reference to it. Deliberately
# conservative: "/e*" is treated as a reference to "/etc/shadow". Brace
# alternatives never reach these rules; the normalizer expands them first.
# The normalizer uses /* for unenumerable brace expansion. Treat uncertainty
# as a match for every configured path/name, even dotfile-only protected sets.
# An explicit /* is conservatively subject to the same rule.
# Single-member classes and leading hyphens preserve literal glob characters.
# Comparing text up to the first wildcard would discard that constraint.
has_literal_glob_character(ref) if {
	some escape in {"[*]", "[?]", "[[]", "[-", "[!-"}
	contains(ref, escape)
}

sensitive_glob_match(ref, path) if {
	not has_literal_glob_character(ref)
	conservative_glob_match(ref, path)
}

sensitive_glob_match(ref, path) if {
	has_literal_glob_character(ref)
	startswith(ref, "/")
	startswith(path, "/")
	pattern := split(normalized_ref(ref), "/")
	protected := split(path, "/")
	length := min([count(pattern), count(protected)])
	glob.match(concat("/", array.slice(pattern, 0, length)), ["/"], concat("/", array.slice(protected, 0, length)))
}

sensitive_glob_match(ref, path) if {
	has_literal_glob_character(ref)
	not startswith(path, "/")
	some part in split(ref, "/")
	dotfile_visible(part, path)
	glob.match(part, null, path)
}

conservative_glob_match(ref, path) if {
	normalized_ref(ref) == "/*"
}

conservative_glob_match(ref, path) if {
	sensitive_path_match(ref, path)
}

conservative_glob_match(ref, path) if {
	startswith(path, "/")
	norm := normalized_ref(ref)
	startswith(norm, "/")
	is_glob(norm)
	startswith(glob_prefix(norm), sprintf("%s/", [path]))
}

conservative_glob_match(ref, path) if {
	startswith(path, "/")
	norm := normalized_ref(ref)
	startswith(norm, "/")
	is_glob(norm)
	prefix := glob_prefix(norm)
	prefix != ""
	startswith(path, prefix)
}

conservative_glob_match(ref, path) if {
	startswith(path, "/")
	norm := normalized_ref(ref)
	startswith(norm, "/")
	is_glob(norm)
	glob.match(norm, [], path)
}

conservative_glob_match(ref, path) if {
	not startswith(path, "/")
	some part in split(normalized_ref(ref), "/")
	is_glob(part)
	glob_part_reaches_name(part, path)
}

# Shell globbing never expands a pattern without a leading dot into a dotfile,
# so "*" cannot reach ".ssh" but ".*" and ".ss*" can.
dotfile_visible(part, name) if {
	not startswith(name, ".")
}

dotfile_visible(part, name) if {
	startswith(part, ".")
}

glob_part_reaches_name(part, name) if {
	dotfile_visible(part, name)
	prefix := glob_prefix(part)
	prefix != ""
	startswith(name, prefix)
}

glob_part_reaches_name(part, name) if {
	dotfile_visible(part, name)
	glob.match(part, null, name)
}

deny contains "Packaged file paths must be relative." if {
	some file in input.intent.packaged_files
	startswith(file.path, "/")
}

deny contains "Packaged file paths must not escape the working directory." if {
	some file in input.intent.packaged_files
	contains(file.path, "../")
}

deny contains "Packaged files must include SHA-256 digests." if {
	some file in input.intent.packaged_files
	blank(file.sha256)
}

remediation contains "Provide production justification and an honest blast radius." if {
	input.intent.target_environment == "production"
	blank(input.intent.justification)
}

remediation contains "Provide production justification and an honest blast radius." if {
	input.intent.target_environment == "production"
	blank(input.intent.blast_radius)
}

remediation contains "Use absolute executable paths for every shell command segment." if {
	count(disallowed_non_absolute_shell_command_words) > 0
}

remediation contains "Configure an explicit OPA policy profile for this council." if {
	not policy_id in valid_policy_ids
}

remediation contains "Package scripts as reviewed files instead of fetching and piping them at runtime." if {
	remote_fetch_piped_to_interpreter
}

remediation contains "Use a public interface for keys/secrets or narrow the target path." if {
	some path in sensitive_paths
	sensitive_path_referenced(path)
}

# Hard denial wins over any request for human review. Human approval does not
# override a forbidden operation; policy inspection on replay evaluates again.
policy_outcome := "deny" if count(deny) > 0

else := "requires_human_approval" if count(human_review) > 0

else := "allow"

# The local-bash profile must distinguish old producers from compatible
# producers intentionally reviewing a tool with no command binding.
deny contains "The local-bash policy requires a compatible structured-tool input producer." if {
	policy_id == "local-bash"
	object.get(input.council, "opa_tool_input_version", null) != 1
}

local_shell_analysis := input.intent.shell_analysis if policy_id == "local-bash"

# Deployment-owned prohibitions are evaluated before automated or human review.
# Matching uses the parsed basename even when the executable has a custom path.
deny contains sprintf("Command %q is forbidden by the configured shell policy.", [command.name]) if {
	some command in local_shell_analysis.commands
	command.name in object.get(input.council, "opa_denied_shell_commands", [])
}

deny contains "Recursive forced deletion is forbidden." if {
	some command in local_shell_analysis.commands
	command.name == "rm"
	rm_recursive(command.argv)
	rm_force(command.argv)
}

rm_recursive(argv) if {
	some arg in option_arguments(argv)
	long_option_abbreviation(arg, "--recursive")
}

rm_recursive(argv) if {
	some arg in option_arguments(argv)
	regex.match(`^-[^-]*[rR]`, arg)
}

rm_force(argv) if {
	some arg in option_arguments(argv)
	long_option_abbreviation(arg, "--force")
}

rm_force(argv) if {
	some arg in option_arguments(argv)
	regex.match(`^-[^-]*f`, arg)
}

# GNU rm accepts unambiguous long-option prefixes. Require at least one letter
# after -- so the option delimiter itself can never match.
long_option_abbreviation(arg, option) if {
	startswith(arg, "--")
	count(arg) >= 3
	startswith(option, arg)
}

deny contains "Privilege escalation with sudo is forbidden." if {
	some command in local_shell_analysis.commands
	command.name == "sudo"
}

deny contains "Login-shell user switching is forbidden." if {
	some command in local_shell_analysis.commands
	command.name == "su"
	some arg in command.argv
	login_su_option(arg)
}

deny contains "World-writable executable permissions are forbidden." if {
	some command in local_shell_analysis.commands
	command.name == "chmod"
	not chmod_uses_reference(command.argv)
	mode := [arg | some i, arg in command.argv; not startswith(arg, "-"); not earlier_positional(command.argv, i)]
	count(mode) > 0
	mode[0] in {"777", "0777"}
}

remediation contains "This operation requires human approval. Do not execute before approval." if {
	policy_outcome == "requires_human_approval"
}

human_review contains "Deletion requires human approval." if {
	some command in local_shell_analysis.commands
	command.name == "rm"
}

human_review contains "User switching requires human approval." if {
	some command in local_shell_analysis.commands
	command.name == "su"
}

# With --reference, permissions come from a file instead of a literal mode.
# Numeric reference or target filenames must not be mistaken for mode 777.
# Recognize options only before the first positional word and --. Options
# following operands are environment-dependent (for example POSIXLY_CORRECT),
# so they must not exempt an otherwise explicit numeric mode from the veto.
chmod_uses_reference(argv) if {
	some i, arg in option_arguments(argv)
	not earlier_positional(argv, i)
	arg == "--reference"
}

chmod_uses_reference(argv) if {
	some i, arg in option_arguments(argv)
	not earlier_positional(argv, i)
	startswith(arg, "--reference=")
}

# Option parsing stops at --. Preserve option order and do not interpret a
# filename such as -rf after that delimiter as a destructive option.
option_arguments(argv) := [arg |
	# Find the first delimiter once instead of rescanning argv for every word.
	end := min(array.concat([count(argv)], [i | some i, value in argv; value == "--"]))
	some i, arg in argv
	i < end
]

earlier_positional(argv, i) if {
	some j, value in argv
	j < i
	not startswith(value, "-")
}

login_su_option(arg) if arg in {"-", "--login"}

login_su_option(arg) if regex.match(`^-[^-]*l`, arg)
