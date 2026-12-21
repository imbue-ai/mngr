<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr list

**Synopsis:**

```text
mngr [list|ls] [--stdin] [--schema] [--hosts] [--ids] [--addrs] [--fields FIELDS] [--sort CEL] [--include CEL] [--exclude CEL] [--provider PROVIDER] [--running] [--stopped] [--archived] [--active] [--local] [--remote] [--project PROJECT] [--limit N] [--on-error MODE]
```

List all agents managed by mngr.

Displays agents with their status, host information, and other metadata.
Supports filtering, sorting, and multiple output formats.

With --hosts, lists hosts instead of agents -- including agent-less hosts and
destroyed-but-persisted host records -- with each host's labels and the agents
on it. Only --provider and the output-format options combine with --hosts.

Alias: ls

**Usage:**

```text
mngr list [OPTIONS]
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
| `--provider` | text | Show only agents using specified provider (repeatable) | None |
| `--stdin` | boolean | Read agent and host IDs or names from stdin (one per line) | `False` |

## Output Format

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--ids` | boolean | Print only agent IDs, one per line | `False` |
| `--addrs` | boolean | Print only agent addresses (name@host.provider), one per line | `False` |
| `--schema` | boolean | List the fields referenceable in --include/--exclude, --sort, and --fields/--format (with their types and the contexts they work in), instead of listing agents. | `False` |
| `--hosts` | boolean | List hosts instead of agents, including agent-less hosts and destroyed-but-persisted host records, with each host's labels. Combinable only with --provider and the output format. | `False` |
| `--fields` | text | Which fields to include (comma-separated) | None |
| `--header` | text | Override column header label (format: FIELD=LABEL, repeatable) | None |
| `--sort` | text | Sort by CEL expression(s) with optional direction, e.g. 'name asc, create_time desc'; enables sorted (non-streaming) output [default: create_time] | `create_time` |
| `--limit` | integer | Limit number of results (applied after fetching from all providers) | None |

## Error Handling

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--on-error` | choice (`abort` &#x7C; `continue`) | What to do when errors occur: abort (stop immediately) or continue (keep going). The default is continue, so a single unreachable or unauthenticated provider does not block a listing the other providers can still serve -- its failure is reported in the errors channel and the process still exits non-zero (provider-inaccessible). | `continue` |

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

## CEL Filter Examples

CEL (Common Expression Language) filters allow powerful, expressive filtering of agents.
All agent fields from the "Available Fields" section can be used in filter expressions.

**Simple equality filters:**
- `name == "my-agent"` - Match agent by exact name
- `state == "RUNNING" || state == "RUNNING_BACKGROUND"` - Match agents with a turn in flight or background tasks recorded, which is what `--running` selects
- `host.provider == "docker"` - Match agents on Docker hosts
- `type == "claude"` - Match agents of type "claude"
- `labels.project == "mngr"` - Match agents with a specific project label

**Compound expressions:**
- `(state == "RUNNING" || state == "RUNNING_BACKGROUND") && host.provider == "modal"` - Agents working on Modal (`&&` binds tighter than `||`, so the parentheses are load-bearing)
- `state == "STOPPED" || state == "FAILED"` - Stopped or failed agents
- `host.provider == "docker" && name.startsWith("test-")` - Docker agents with names starting with "test-"

**String operations:**
- `name.contains("prod")` - Agent names containing "prod"
- `name.startsWith("staging-")` - Agent names starting with "staging-"
- `name.endsWith("-dev")` - Agent names ending with "-dev"

**Numeric comparisons:**
- `runtime_seconds > 3600` - Agents running for more than an hour
- `idle_seconds < 300` - Agents active in the last 5 minutes
- `host.resource.memory_gb >= 8` - Agents on hosts with 8GB+ memory
- `host.uptime_seconds > 86400` - Agents on hosts running for more than a day
- `size(host.published_endpoints) > 0` - Agents on hosts created with `--publish` (each endpoint has `guest_port`, `protocol`, `host` and `host_port`)

**Existence checks:**
- `has(url)` - Agents that have a URL set
- `has(host.ssh)` - Agents on remote hosts with SSH access
- `has(labels.foo)` - Agents that have a `foo` label set
- `background_tasks.exists(t, t.kind == "SHELL")` - Agents RUNNING_BACKGROUND on a command they left running (each background task has `name`, `kind`, `native_type`, `started_at` and `last_seen_at`)
- `has(turn_end.kind) && turn_end.kind == "FAILED"` - Agents whose last turn died on an error (`turn_end` has `kind`, `native_type` and `ended_at`, and is null while a turn is open)



## Available Fields

Every field below can be used in CEL expressions for `--include`/`--exclude` and `--sort` (which share one evaluation context).

Fields marked `(cel only)` cannot be used in `--fields`/`--format` template strings; all others can. (Only the computed fields age/runtime/idle are `cel`-only.)

**Agent fields:**
- `id` - Agent ID
- `name` - Agent name
- `type` - Agent type (claude, codex, etc.)
- `command` - Command used to start the agent
- `work_dir` - Working directory
- `initial_branch` - Git branch mngr placed this agent's work_dir on at creation, whether it created the branch or checked out one that already existed. Read back from the work_dir after checkout, so it is None when the work_dir ended up on no branch at all (--branch accepts any checkout target, and a commit or tag detaches). Recorded at create time and not re-read, so an agent that checks out a different branch itself is not reflected here; None for transfer modes that involve no git (none, rsync).
- `create_time` - Creation timestamp
- `start_on_boot` - Whether agent starts on host boot
- `state` - Agent lifecycle state (STOPPED/RUNNING/RUNNING_BACKGROUND/WAITING/REPLACED/RUNNING_UNKNOWN_AGENT_TYPE/DONE/UNKNOWN)
- `pid` - PID of the agent's main process (e.g. claude) in its host's PID namespace, populated when the agent is running; None for stopped agents. Only watchable in-process (e.g. via psutil) when the host is the local machine (its provider is 'local').
- `background_tasks` - The background tasks the agent left running after its turn, each with its name, kind, native_type, started_at and last_seen_at. Non-empty exactly where the state is RUNNING_BACKGROUND
- `turn_end` - How and when the agent's last turn ended: its kind (COMPLETED, FAILED or INTERRUPTED), native_type (the harness's own word, e.g. an API error name) and ended_at. None while a turn is open, when the agent's harness records no turn end, for an agent created before mngr recorded it, and for an agent whose host is offline
- `turn_end.kind` - How the turn ended
- `turn_end.native_type` - The harness's own word for how the turn ended, e.g. `model_not_found`, with control characters replaced; empty when the file has none
- `turn_end.ended_at` - Instant mngr recorded the turn's end
- `url` - Agent URL (reported)
- `session_title` - The title the agent's harness shows for its session, as the harness reported it, cut to its first 200 characters and with control characters replaced: a title the harness generated, or a name the user gave the session inside the harness. None until the harness reports one, for an agent created before mngr recorded it, and for an agent whose host is offline
- `start_time` - Last start time (reported)
- `runtime_seconds` - Runtime in seconds
- `user_activity_time` - Last user activity (reported)
- `agent_activity_time` - Last agent activity (reported)
- `idle_seconds` - Idle time in seconds
- `idle_mode` - Idle detection mode
- `idle_timeout_seconds` - Idle timeout in seconds
- `activity_sources` - Activity sources used for idle detection
- `labels` - Agent labels (key-value pairs)
- `plugin` - Plugin-specific fields

**Host fields:**
- `host` - Host information
- `host.id` - Host ID
- `host.name` - Host name
- `host.provider_name` - Provider that owns the host
- `host.state` - Current host state (RUNNING, STOPPED, etc.)
- `host.image` - Host image (Docker image name, Modal image ID, etc.)
- `host.tags` - Metadata tags for the host
- `host.boot_time` - When the host was last started
- `host.uptime_seconds` - How long the host has been running
- `host.resource` - Resource limits for the host
- `host.resource.cpu` - CPU resources
- `host.resource.cpu.count` - Number of CPUs allocated to the host
- `host.resource.cpu.frequency_ghz` - CPU frequency in GHz (None if not reported by provider)
- `host.resource.memory_gb` - Allocated memory in GB
- `host.resource.disk_gb` - Allocated disk space in GB (None if not reported)
- `host.resource.gpu` - GPU resources (None if no GPU allocated)
- `host.resource.gpu.count` - Number of GPUs allocated to the host
- `host.resource.gpu.model` - GPU model name (e.g., 'NVIDIA A100')
- `host.resource.gpu.memory_gb` - GPU memory in GB per GPU
- `host.ssh` - SSH access details (remote hosts only)
- `host.ssh.user` - SSH username
- `host.ssh.host` - SSH hostname
- `host.ssh.port` - SSH port
- `host.ssh.key_path` - Path to SSH private key
- `host.ssh.known_hosts_path` - Path to the known_hosts file pinning this host's SSH host key, when the provider configured strict host-key checking. Consumers should prefer this over deriving the file's location from key_path.
- `host.ssh.command` - Full SSH command to connect
- `host.published_endpoints` - Where each port the host was created with --publish is reachable from this client
- `host.snapshots` - List of available snapshots
- `host.is_locked` - Whether the host is currently locked for an operation
- `host.locked_time` - When the host was locked
- `host.plugin` - Plugin-defined fields
- `host.ssh_activity_time` - Last SSH activity time (from host-level activity/ssh file mtime)
- `host.failure_reason` - Reason for failure if the host failed during creation

**Computed and alias fields:**
- `age` `(cel only)` - Seconds since create_time.
- `runtime` `(cel only)` - Alias for runtime_seconds.
- `idle` `(cel only)` - Seconds since the most recent activity across user_activity_time, agent_activity_time, and host.ssh_activity_time (only present when at least one is set).
- `host.provider` - Alias for host.provider_name (the documented short form).
- `project` - Alias for labels.project (mirrors the --project filter flag).

**Dynamic fields:**
- `labels.$KEY` - A specific agent label value (e.g. labels.project).
- `plugin.$PLUGIN_NAME.*` - Plugin-defined agent fields (e.g. plugin.chat_history.messages).
- `host.tags.$KEY` - A specific host label/tag value (e.g. host.tags.env).
- `host.plugin.$PLUGIN_NAME.*` - Host plugin fields (e.g. host.plugin.aws.iam_user).

**Notes:**
- You can use Python-style list slicing for list fields (e.g. `host.snapshots[0]` for the first snapshot, `host.snapshots[:3]` for the first 3).

## See Also

- [mngr create](./create.md) - Create a new agent
- [mngr connect](./connect.md) - Connect to an existing agent
- [mngr destroy](./destroy.md) - Destroy agents
- [mngr help multi_target](../generic/multi_target.md) - Behavior when some agents cannot be accessed
- [mngr help common](../generic/common.md) - Common CLI options for output format, logging, etc.

## Examples

**List all agents**

```bash
$ mngr list
```

**List only running agents**

```bash
$ mngr list --running
```

**List agents on Docker hosts**

```bash
$ mngr list --provider docker
```

**List agents for a project**

```bash
$ mngr list --project mngr
```

**List agents with a specific label**

```bash
$ mngr list --label env=prod
```

**List agents with a specific host label**

```bash
$ mngr list --host-label env=prod
```

**List agents as JSON**

```bash
$ mngr list --format json
```

**List hosts (agent-less ones included) with their labels**

```bash
$ mngr list --hosts --format json
```

**Filter with CEL expression**

```bash
$ mngr list --include 'name.contains("prod")'
```

**Sort by name descending**

```bash
$ mngr list --sort 'name desc'
```

**Sort by multiple fields**

```bash
$ mngr list --sort 'state, name asc, create_time desc'
```

**Custom column header**

```bash
$ mngr list --fields name,labels.env --header labels.env=ENV
```
