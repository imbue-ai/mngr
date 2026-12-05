- An agent class can refuse the CLI installed on a host: `verify_installed_cli_is_supported(host)` runs before an agent with no session up is launched, and before `mngr upgrade` stages an agent's files, where a refusal is reported as `failed <name>: start_check (...); untouched`. The base class refuses nothing.

- The plugin catalog's grok signal accepts Grok Build 2.x's version line, `grok 2.0.9 (a43f92cc35ed, public 1.0.100) [unified]`.

- `verify_pinned_cli_version` takes an optional `own_version_pattern`: the pin is then compared with that pattern's first group, for a `--version` line that names other versions beside the CLI's own.

- Agent classes declare `alternate_process_name_prefixes` in place of `alternate_process_names`: the lifecycle probe takes a process for the agent when its `ps` name starts with a declared prefix, for a name that carries a version (grok's `agent-host-2.0.`).
