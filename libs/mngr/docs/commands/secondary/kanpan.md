<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr kanpan

**Synopsis:**

```text
mngr kanpan [--include CEL] [--exclude CEL] [--running] [--stopped] [--archived] [--active] [--local] [--remote] [--project PROJECT]
```

TUI board showing agents grouped into sections with PR status.

Launches a terminal UI that displays all mngr agents grouped into sections.
By default the sections follow each agent's PR (done, in review, in progress,
muted); `plugins.kanpan.sections` replaces them with your own CEL rules, and
`plugins.kanpan.sort` orders the agents within each section.

Each agent shows its name, the session title its harness reports, its current
state, and associated GitHub PR information including PR number, state
(open/closed/merged), and CI check status.

The display auto-refreshes every 10 minutes. Press 'r' to refresh manually,
or 'q' to quit.

Pass `--format json` (or `jsonl`) to skip the TUI and print a single board
snapshot for programmatic use instead. JSON emits one object with the ordered
columns, agents grouped into sections, and any fetch errors; JSONL emits one
agent record per line (in board order) followed by any error lines. Each agent
carries both the pre-rendered cells and the structured field values (PR number,
CI status, etc.).

Pass `--print-default-settings` to print the TOML file of default settings
kanpan reads under your mngr settings, such as the STATE column's colors.

Supports CEL filtering via --include/--exclude plus alias flags (--running,
--stopped, --archived, --active, --local, --remote, --project, --label,
--host-label). See `mngr list --help` for the full filter reference; the same
flags work identically here.

Requires the gh CLI to be installed and authenticated for GitHub PR information.

**Usage:**

```text
mngr kanpan [OPTIONS]
```
**Options:**

## Filtering

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--include` | text | Include agents matching CEL expression (repeatable) | None |
| `--exclude` | text | Exclude agents matching CEL expression (repeatable) | None |
| `--running` | boolean | Show only agents with a turn in flight or background tasks recorded (alias for --include 'state == "RUNNING" &#x7C;&#x7C; state == "RUNNING_BACKGROUND"') | `False` |
| `--stopped` | boolean | Show only stopped agents (alias for --include 'state == "STOPPED"') | `False` |
| `--archived` | boolean | Show only archived agents (alias for --include 'has(labels.archived_at)') | `False` |
| `--active` | boolean | Show only active agents (anything not archived/destroyed/crashed/failed) | `False` |
| `--local` | boolean | Show only local agents (alias for --include 'host.provider == "local"') | `False` |
| `--remote` | boolean | Show only remote agents (alias for --exclude 'host.provider == "local"') | `False` |
| `--project` | text | Show only agents with this project label (repeatable; '.' expands to the current project) | None |
| `--label` | text | Show only agents with this label (format: KEY=VALUE, repeatable) [experimental] | None |
| `--host-label` | text | Show only agents on hosts with this host label (format: KEY=VALUE, repeatable) | None |

## Common

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--format` | text | Output format (human, json, jsonl, FORMAT): Output format for results. When a template is provided, fields use standard python templating like 'name: {agent.name}' See below for available fields. | `human` |
| `-q`, `--quiet` | boolean | Suppress all console output | `False` |
| `-v`, `--verbose` | integer range | Increase verbosity (default: BUILD); -v for DEBUG, -vv for TRACE | `0` |
| `--log-file` | path | Path to log file (overrides default ~/.mngr/events/logs/<timestamp>-<pid>.json) | None |
| `--log-commands`, `--no-log-commands` | boolean | Log commands that were executed | None |
| `--headless` | boolean | Disable all interactive behavior (prompts, TUI, editor). Also settable via MNGR_HEADLESS env var or 'headless' config key. | `False` |
| `--safe` | boolean | Always query all providers during discovery (disable event-stream optimization). Use this when interfacing with mngr from multiple machines. | `False` |
| `--plugin`, `--enable-plugin` | text | Enable a plugin [repeatable] | None |
| `--disable-plugin` | text | Disable a plugin [repeatable] | None |
| `-S`, `--setting` | text | Override a config setting for this invocation (KEY=VALUE, dot-separated paths; append __extend to the leaf key to extend list/dict/set fields) [repeatable] | None |
| `-h`, `--help` | boolean | Show this message and exit. | `False` |

## Other Options

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--print-default-settings` | boolean | Print kanpan's default settings, the TOML it reads under your settings, and exit | `False` |

## See Also

- [mngr list](../primary/list.md#filtering) - List agents (see its Filtering section for the full flag reference)

## Examples

**Launch the kanpan board**

```bash
$ mngr kanpan
```

**Show only agents for a specific project**

```bash
$ mngr kanpan --project mngr
```

**Show only running agents**

```bash
$ mngr kanpan --running
```

**Show stopped agents with a specific label**

```bash
$ mngr kanpan --stopped --label env=prod
```

**Print the board as JSON for scripting**

```bash
$ mngr kanpan --format json
```

**Print kanpan's default settings**

```bash
$ mngr kanpan --print-default-settings
```
