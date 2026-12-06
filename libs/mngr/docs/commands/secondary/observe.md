<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr observe

**Synopsis:**

```text
mngr observe [--events-dir DIR] [--discovery-only] [--stream-events]
```

Observe agent state changes across all hosts [experimental].

Continuously monitors agent state across all hosts and writes
events to local JSONL files:

- <events-dir>/events/mngr/agents/events.jsonl: individual and full agent state snapshots
- <events-dir>/events/mngr/agent_states/events.jsonl: only when the lifecycle state field changes

The agents file is rotated to events.jsonl.<timestamp> once it reaches 50 MiB,
just before a full state snapshot, so the live file always begins with one.
Only the most recent rotated file is kept.

The observer:
1. Loads base state from event history (if available) to detect state changes since last run
2. Runs host discovery to track which hosts are online
3. Streams activity events from each online host (agent hooks write them, and
   mngr create writes one once the agent it made is up)
4. When activity is detected, fetches and emits agent state for the affected host
5. Periodically (every 5 minutes) emits a full state snapshot of all agents

Only one instance per output directory can run at a time (enforced via file lock).
Use --events-dir to write events to a different directory, allowing multiple
observers to run simultaneously for different output locations.

With --discovery-only, only the host/agent discovery stream is emitted as JSONL
to stdout. This is useful for programmatically tracking which agents and hosts
exist without the full observe overhead.

With --stream-events, the full observer additionally echoes each agents-stream
event (AGENT_STATE, AGENTS_FULL_STATE, AGENT_REMOVED) to stdout as compact JSONL,
in addition to writing the usual event files. A parent process can then consume
live agent lifecycle state -- including event-driven detection of an agent
process dying on its own -- by reading this observer's stdout.

Press Ctrl+C to stop.

**Usage:**

```text
mngr observe [OPTIONS]
```
## Arguments



**Options:**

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
| `--events-dir` | path | Base directory for the full observer's event output files and lock. Defaults to MNGR_HOST_DIR (~/.mngr). Has no effect with --discovery-only (the discovery log always lives under the default host dir). | None |
| `--discovery-only` | boolean | Stream only discovery events as JSONL (hosts and agents discovered/destroyed). Polls each provider independently on its own loop, emitting a per-provider snapshot as each finishes, then tails the event file for updates. Between a provider's polls, each host its last poll listed as running is re-read every few seconds (host_discovery_poll_interval_seconds), and only what changed is emitted as per-host events. Does not start activity streams or emit agent state events. | `False` |
| `--stream-events` | boolean | Echo each agents-stream event (AGENT_STATE, AGENTS_FULL_STATE, AGENT_REMOVED) to stdout as compact JSONL, in addition to writing the event files. Lets a parent process consume live agent lifecycle state (including event-driven process death) by reading this observer's stdout. Cannot be combined with --discovery-only. | `False` |
| `--daemonize`, `--no-daemonize` | boolean | When not daemonized (default), exit if the parent process dies. Use --daemonize to keep running independently. | `False` |

## See Also

- [mngr list](../primary/list.md) - List available agents
- [mngr event](./event.md) - View events from an agent or host

## Examples

**Start observing all agents**

```bash
$ mngr observe
```

**Write events to a custom directory**

```bash
$ mngr observe --events-dir /path/to/events
```

**Start in quiet mode**

```bash
$ mngr observe --quiet
```

**Stream only discovery events**

```bash
$ mngr observe --discovery-only
```

**Stream full agent state events to stdout**

```bash
$ mngr observe --stream-events
```
