# imbue-mngr-pair

Continuous file synchronization between an agent and your local directory.

A plugin for [mngr](https://github.com/imbue-ai/mngr) that adds the `mngr pair` command. Launch with `mngr pair <agent>`.

## Overview

`mngr pair` watches for file changes on both sides and syncs them in real-time using [unison](https://github.com/bcpierce00/unison). If both directories are git repositories, it first synchronizes git state (branches and commits) before starting continuous file sync. This lets you edit alongside an agent, reviewing and modifying its work as it happens.

## Requirements

- `unison` (file synchronization tool), version 2.54 or newer, plus its
  `unison-fsmonitor` helper -- unison watches for changes through that helper, so
  continuous sync needs both binaries. (2.52 is where unison versions began to
  interoperate; 2.54 is where unison stopped starting over by itself after a lost
  connection, which `mngr pair` handles instead -- see below.)
  - macOS: `brew install unison` and `brew install autozimu/formulas/unison-fsmonitor`
  - Linux: take both from a [unison release](https://github.com/bcpierce00/unison/releases).
    `apt-get install unison` is not enough: the Debian and Ubuntu package contains no
    `unison-fsmonitor` (and no separate package provides one), and Ubuntu 22.04's unison
    is 2.51 and Debian's is 2.53, both too old regardless.

Pairing with an agent on a remote host needs the same two binaries *on that host*,
because unison is a client/server protocol rather than a one-shot copy: a second unison
runs on the host and watches its own side. mngr uses what is already installed there if
it is usable, and otherwise installs a pinned static build into `~/.mngr/bin` on the
host. That build only exists for Linux x86_64 (upstream has never published a Linux
arm64 binary), so on any other platform you have to install unison and
`unison-fsmonitor` yourself.

## Usage

```bash
# Basic pairing with an agent
mngr pair my-agent

# Pair to a specific local directory
mngr pair my-agent --target ./local-dir

# One-way sync (agent to local only)
mngr pair my-agent --sync-direction=forward

# One-way sync (local to agent only)
mngr pair my-agent --sync-direction=reverse

# Prefer source files on conflicts
mngr pair my-agent --conflict=source

# Filter to specific files
mngr pair my-agent --include "*.py" --exclude "__pycache__/*"

# Pair a subdirectory of the agent
mngr pair my-agent:/subdir --target ./local-dir


# Pair with an agent running on a remote host
mngr pair my-agent@my-vps

# Skip the git requirement
mngr pair my-agent --no-require-git
```

## Options

### Sync behavior

- `--sync-direction MODE` -- `both` (bidirectional, default), `forward` (agent to local), `reverse` (local to agent)
- `--conflict MODE` -- Conflict resolution for bidirectional sync: `newer` (most recent mtime, default), `source`, `target`
- `--include PATTERN` / `--exclude PATTERN` -- Glob patterns for selective sync (repeatable). `.git` is always excluded.
- `--no-local-deletions` -- Never delete anything in the local directory. A file deleted on the agent's side stays here, and a file moved there leaves its old name here too. Deletions made locally still reach the agent.

### `--include` polls rather than watches

Restricting a sync with `--include` is incompatible with `unison-fsmonitor`,
which fails every event it sees on a replica narrowed by `-path`. Such a sync
therefore polls every couple of seconds instead of watching, which is a little
slower to notice a change and otherwise identical.

### Git handling

- `--require-git` / `--no-require-git` -- Require both sides to be git repos (default: enabled)
- `--uncommitted-changes MODE` -- How to handle uncommitted changes during initial git sync: `stash`, `clobber`, `merge`, `fail` (default)

Press Ctrl+C to stop the sync. `SIGTERM` stops it the same way, so a supervising
process can shut pairing down cleanly. Either way unison is stopped with it.

### A lost connection is reconnected

unison exits when its connection to the remote host goes away (its repeat mode
has code to start over, but from 2.54 on upstream has it disabled "until a
better retry strategy is devised"). `mngr pair` starts it again instead, as long
as the host had answered at least once in this pairing. Starting unison is an
ssh handshake and a walk of both replicas, so while the host is away the command
only asks its ssh port for a TCP connection every 2 seconds, and starts unison
once the port accepts one: the sync is back within seconds of the network, and
nothing heavy runs in the meantime. Between runs that reach the port but still
end without connecting it waits 1, 2, 5 and then 10 seconds, so a host whose
sshd is up but whose unison is not is not hammered. (unison before 2.54 would
start over by itself instead, blindly every 10 seconds, racing this; that is why
2.54 is the floor.) The ssh it runs asks the host for a sign of life every 5
seconds and gives the connection
up after 15 seconds without one, so a laptop that slept or changed networks
notices within about 15 seconds rather than when TCP gives up, and no connect
attempt is allowed more than 10 seconds. A connection that never came up at all
(a refused key, a host that is not there) is reported at once, as before.

### A lock file left by a killed unison is cleared

unison keeps an archive of the last synchronized state beside each replica (in
`~/.unison` on each end) and locks it two or three times per pass, to save the
archive: about five round trips to the host each time plus the write, measured
at 0.6 to 1.4 s with the host a Modal sandbox 100 to 270 ms away and archives of
up to 100,000 files. It drops the lock when it exits or when its connection
closes, so a lost connection never leaves one. A unison killed
outright while saving does: the host's, when its container is stopped or it is
killed for memory, or this computer's, when `mngr pair` itself is killed. Plain
unison then refuses to run every later pairing of the same two directories,
printing "the archives are locked" and the file to delete, until someone deletes
it by hand.

The lock file is empty and records nothing of its holder, so its age is all
there is to go on. `mngr pair` reads the age of each file unison names, on the
host and on this computer, by the clock of the machine the file is on. A file
older than 30 seconds has outlived any save: it was left behind, and unison is
started once more telling it to ignore the lock; unison deletes the file when it
next saves, so the protection against two unisons writing one archive is back
for the run after. A younger file may still be held by a unison that is saving
right now (another pairing of the same two directories, or the host's end of a
connection this computer has already lost), so `mngr pair` waits until the file
would be that old and starts unison again plainly; that run either finds the
lock gone or refuses again over a file that is now old enough to ignore. The
lock is ignored only on that one run, and only after a run that was not already
told to ignore it, so a lock that somehow survives ends the pairing with an
error naming the file rather than an endless restart.

### Machine-readable output

With `--format jsonl` the command streams one JSON object per line. Three of them
mark the lifecycle: `pair_started` (the two paths have been resolved and work is
about to begin), `pair_syncing` (unison has reached both replicas and is
comparing them; a run that dies in its handshake never emits it), and
`pair_stopped` (the sync has ended). A fourth,
`pair_transferring`, carries `is_transferring` and fires when unison starts
moving bytes and again when it settles -- a sync spends nearly all its life up
but idle. The first pass always ends with one carrying `is_transferring: false`,
even when it found nothing to move, so that event is the word that the two
replicas have been compared and are level; `pair_syncing` alone only says
unison is up. A fifth, `pair_reconnecting`, says unison lost its connection to
the host and will be started again once the host answers: it carries `reason`
(what unison and ssh said), and the next `pair_syncing` says it is back. A
sixth, `pair_clearing_stale_locks`, says unison refused to run over archive lock
files left by an interrupted earlier run and is being started again past them:
it carries `lock_files`, each with the `path` unison named, the `host` it is on
and its `age_seconds`, and the next `pair_syncing` says the sync is up. A
seventh, `pair_waiting_for_lock`, says unison refused to run over lock files
young enough to be another unison's: it carries the same `lock_files` (an
`age_seconds` of null is a file already gone) and `wait_seconds`, how long until
unison is started again plainly.

## Limitations

- Remote hosts need unison 2.54+ *and* `unison-fsmonitor`; mngr can only install those
  for Linux x86_64, so elsewhere (notably Linux arm64, for which upstream publishes no
  binary at all) you must install them yourself. A host carrying only the distro unison
  counts as not having them.
- Clock skew between machines can affect the `newer` conflict mode -- which matters
  more when pairing with a remote agent, since the two clocks are genuinely separate.
