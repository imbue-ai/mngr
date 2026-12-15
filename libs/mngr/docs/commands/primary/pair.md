<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr pair

**Synopsis:**

```text
mngr pair [SOURCE] [--source <SOURCE>] [--target <DIR>] [--sync-direction <DIR>] [--conflict <MODE>] [--include PATTERN] [--exclude PATTERN] [--[no-]start] [--[no-]ignore-archives] [--[no-]links] [--[no-]local-deletions]
```

Continuously sync files between an agent and local directory [experimental].

This command establishes a bidirectional file sync between an agent's working
directory and a local directory. Changes are watched and synced in real-time.

If git repositories exist on both sides, the command first synchronizes git
state (branches and commits) before starting the continuous file sync.

Remote agents are supported. unison is a client/server protocol, so pairing
with a remote agent runs a second unison on the host over mngr's own SSH
transport. mngr uses whatever usable unison is already installed there, and
otherwise installs a pinned static build into ~/.mngr/bin on the host. Both
ends need unison 2.54 or newer -- older versions start over by themselves
after a lost connection, which mngr handles instead -- along with the
unison-fsmonitor helper that unison watches for changes
through. The unison packaged by Debian and Ubuntu has no such helper, so it
does not count as usable. mngr only installs that build for Linux x86_64
(upstream publishes no Linux arm64 binary at all), so on any other platform
both binaries have to be installed by hand.

A sync survives losing its connection to a remote host -- a laptop that
slept, a network that went away -- as long as the host had answered once: unison
is started again as soon as the host answers, and the sync picks up where it was.
A unison killed outright while saving its archive (the host's, by a stopped
container or an out-of-memory kill; this computer's, by a kill) leaves a lock
file that would otherwise stop every later pairing of the same two directories.
mngr reads the age of the lock files unison names: one older than 30 seconds
has outlived any save, and unison is started again past it; a younger one may
be held by a unison that is saving right now, so mngr waits until it would be
that old and tries again plainly.

Press Ctrl+C to stop the sync.

During rapid concurrent edits, changes will be debounced to avoid partial writes [future].

**Usage:**

```text
mngr pair [OPTIONS] SOURCE
```
## Arguments

- `SOURCE`: The source (optional)

**Options:**

## Source Selection

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--source` | host_location_address | Source specification: AGENT[@HOST[.PROVIDER]][:PATH] | None |
| `--source-agent` | agent_address | Source agent address (NAME[@HOST[.PROVIDER]]) | None |
| `--source-host` | host_address | Source host address (HOST[.PROVIDER]) | None |
| `--source-path` | text | Path within the agent's work directory, or an absolute path when pairing with a host | None |

## Target

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--target` | path | Local target directory [default: nearest git root or current directory] | None |

## General

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--links`, `--no-links` | boolean | Carry symbolic links inside the directories across. Turn off when the two sides are different machines, where a link's target need not mean the same thing on both. | `True` |
| `--local-deletions`, `--no-local-deletions` | boolean | Carry deletions into the local target. With --no-local-deletions nothing in the local target is ever deleted: a file deleted on the agent's side stays here, and a file moved there leaves its old name here too. | `True` |
| `--ignore-archives`, `--no-ignore-archives` | boolean | Pair as though these two paths had never been paired before. For a caller that just created one of the directories, where any archive from a previous pairing describes a directory that no longer exists. | `False` |
| `--start`, `--no-start` | boolean | Automatically start the host if offline | `True` |

## Git Handling

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--require-git`, `--no-require-git` | boolean | Require that both source and target are git repositories [default: require git] | `True` |
| `--uncommitted-changes` | choice (`stash` &#x7C; `clobber` &#x7C; `merge` &#x7C; `fail`) | How to handle uncommitted changes during initial git sync. The initial sync aborts immediately if unresolved conflicts exist, regardless of this setting. | `fail` |

## Sync Behavior

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--sync-direction` | choice (`both` &#x7C; `forward` &#x7C; `reverse`) | Sync direction: both (bidirectional), forward (source->target), reverse (target->source) | `both` |
| `--conflict` | choice (`newer` &#x7C; `source` &#x7C; `target` &#x7C; `ask`) | Conflict resolution mode (only matters for bidirectional sync). 'newer' prefers the file with the more recent modification time (uses unison's -prefer newer; note that clock skew between machines can cause incorrect results). 'source' and 'target' always prefer that side. 'ask' prompts interactively [future]. | `newer` |

## File Filtering

| Name | Type | Description | Default |
| ---- | ---- | ----------- | ------- |
| `--include` | text | Include files matching glob pattern [repeatable] | None |
| `--exclude` | text | Exclude files matching glob pattern [repeatable] | None |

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

- [mngr rsync](./rsync.md) - One-shot file sync between local and a remote host or agent
- [mngr git](./git.md) - Push or pull git commits between local and a remote agent or host
- [mngr create](./create.md) - Create a new agent
- [mngr list](./list.md) - List agents to find one to pair with

## Examples

**Pair with an agent**

```bash
$ mngr pair my-agent
```

**Pair to specific local directory**

```bash
$ mngr pair my-agent --target ./local-dir
```

**One-way sync (source to target)**

```bash
$ mngr pair my-agent --sync-direction=forward
```

**Prefer source on conflicts**

```bash
$ mngr pair my-agent --conflict=source
```

**Never delete local files**

```bash
$ mngr pair my-agent --no-local-deletions
```

**Filter to specific host**

```bash
$ mngr pair my-agent --source-host localhost
```

**Pair with an agent on a remote host**

```bash
$ mngr pair my-agent@my-vps
```

**Use --source-agent flag**

```bash
$ mngr pair --source-agent my-agent --target ./local-copy
```
