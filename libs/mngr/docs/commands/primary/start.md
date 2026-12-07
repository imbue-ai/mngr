<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr start

**Synopsis:**

```text
mngr start [AGENTS...|-] [--agent <AGENT>] [--host <HOST>] [--restart] [--no-resume] [--resume-message <TEXT>] [--connect] [--dry-run]
```

Start stopped agent(s).

For remote hosts, this restores from the most recent snapshot and starts
the container/instance. For local agents, this starts the agent's tmux
session.

If multiple agents share a host, they will all be started together when
the host starts.

Each started agent is then waited for until it is ready, as its agent type
defines readiness. An agent that is not ready in time is reported as failed
and left as it is, and the command exits non-zero.

Use --restart to stop any running agents first, ensuring a clean start.
Use --no-resume to skip sending the resume message after starting.
Use --resume-message to send a specific message after starting, overriding
any resume message stored on the agent (cannot be combined with --no-resume).

Use '-' in place of agent names to read them from stdin, one per line.

Supports custom format templates via --format. Available fields: name.

With --format json or --format jsonl the result also carries failed_agents,
each agent that was not ready with the reason, and was_host_started, which
says whether a host was actually brought up rather than found already
running.

**Usage:**

```text
mngr start [OPTIONS] [AGENTS]...
```
## Arguments

- `AGENTS`: The agents (optional)

**Options:**

## Target Selection

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--agent` | agent_address | Agent address (NAME[@HOST[.PROVIDER]]) to start (can be specified multiple times) | None |
| `--host` | host_address | Host(s) to start all stopped agents on [repeatable] [future] | None |

## Behavior

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--restart` | boolean | Stop the agent first if it is already running, ensuring a clean start. | `False` |
| `--no-resume` | boolean | Skip sending the resume message after starting. | `False` |
| `--resume-message` | text | Message to send after starting, overriding any resume message stored on the agent. Cannot be combined with --no-resume. | None |
| `--dry-run` | boolean | Show what would be started without actually starting anything | `False` |
| `--connect`, `--no-connect` | boolean | Connect to the agent after starting (only valid for single agent) | `False` |
| `--connect-command` | text | Command to run instead of the builtin connect. MNGR_AGENT_NAME and MNGR_SESSION_NAME env vars are set. | None |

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

## See Also

- [mngr stop](./stop.md) - Stop running agents
- [mngr connect](./connect.md) - Connect to an agent
- [mngr list](./list.md) - List existing agents

## Examples

**Start an agent by name**

```bash
$ mngr start my-agent
```

**Start multiple agents**

```bash
$ mngr start agent1 agent2
```

**Restart a running agent cleanly**

```bash
$ mngr start my-agent --restart
```

**Start and connect**

```bash
$ mngr start my-agent --connect
```

**Start all stopped agents**

```bash
$ mngr list --ids | mngr start -
```

**Preview what would be started**

```bash
$ mngr list --ids | mngr start - --dry-run
```

**Custom format template output**

```bash
$ mngr start agent1 agent2 --format '{name}'
```
