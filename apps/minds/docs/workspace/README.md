# Workspace template documentation

A "workspace" is a persistent mngr agent created from a template repository. The template defines the agent's entire runtime environment.

## Template structure

The template repository (e.g. [default-workspace-template](https://github.com/imbue-ai/default-workspace-template)) contains:

- `.mngr/settings.toml` -- mngr configuration: agent types, create templates, environment variables
- `system/supervisord.conf` (+ `system/supervisord.conf.d/`, if the template splits them out) -- the apps' and background services' `[program:*]` sections, supervised by supervisord
- `system/Dockerfile` -- container image definition
- `CLAUDE.md` -- instructions for the Claude agent
- `.agents/skills/` -- skills available to the agent
- `system/scripts/` -- utility scripts (forward_port.py, etc.)
- `system/apps/` -- everything the user can open as a window on the desktop (system_interface, chat, terminal, files, browser, and user-built apps); `system/services/` -- background services with no window (app_watcher, share_gateway, host_backup, ...); `system/libs/` -- support libraries (bootstrap, workspace_layout -- whose `uv run --no-sync workspace-layout` command is how an agent reads and arranges the desktop, ...)
- `system/config/apps/` -- one record per app the workspace's agent built or installed (`<name>.toml`), written by the template's `app-install` command; the template ships none
- `data/` -- gitignored workspace data (documents, uploads, memories, per-app data, machine state, secrets)

## Key files

### system/supervisord.conf

Declares the apps and background services as `[program:*]` sections that supervisord
starts and supervises (logs under `/var/log/supervisor`). The bootstrap runs
first-boot setup and then execs `supervisord -n -c system/supervisord.conf`:

```ini
[program:system_interface]
command=bash -c "python3 system/scripts/forward_port.py --manifest system/apps/system_interface/app.toml --url http://localhost:8000 && system-interface"
directory=/home/user/workspace
autostart=true
autorestart=true

[program:chat]
command=chat-app
directory=/home/user/workspace
autostart=true
autorestart=true

[program:terminal]
command=terminal-app
directory=/home/user/workspace
autostart=true
autorestart=true
```

A template may instead put each program in its own file and pull them in with an
`[include]` glob, so that adding or removing one never edits a file another piece of
work owns:

```ini
# system/supervisord.conf
[include]
files = supervisord.conf.d/*.conf
```

The program file of an app the workspace's agent built or installed is generated, by the template's
`app-install` command, from the app's manifest (`app.toml`) and its record: it begins with a comment
saying so, registers the app through the same `forward_port.py --manifest ... --url` call, and passes
the app's port in the program's environment. It is changed by changing the manifest and running
`app-install regenerate`, never by hand.

This config is also read from outside the workspace -- the evals evidence capture
joins each registered app to the program that registered it by scanning these
blocks -- and such a reader works against either shape only if it reads the
drop-ins too: `configparser` does not follow `[include]`, and that is a supervisord
feature rather than a configparser one. The drop-in directory is fixed at
`system/supervisord.conf.d/` by the template's own layout test, so read it by
name.

### data/.state/apps.toml

Tracks app ports for forwarding. Written by apps via `system/scripts/forward_port.py`:

```toml
[[apps]]
name = "web"
url = "http://localhost:8000"
global = true
```

### data/.secrets

Contains environment variable exports injected by the desktop client.
While the workspace is published, `data/.secrets/share.env` holds the
share materials the share-gateway service watches for (alongside
`data/.secrets/share_grants.toml`, the grants document gating access):

```bash
export SHARE_WORKSPACE_DOMAIN=host-<hex>.<user>.us1.example.com
export SHARE_RELAY_TOKEN=...
export SHARE_CONNECTOR_URL=https://...
export SHARE_BROKER_URL=https://...
```

Note that share.env carries no relay endpoint: the share-gateway fetches
its current relay set from the connector's `GET /shares/assignment`
endpoint (authenticated by the relay token) and re-polls it every ten
minutes (the connector sets the interval), so relay fleet changes never
require re-injecting materials.

The grants document lists who may visit, by account id (`users`), by
email (`emails`, email grants the gateway upgrades to account ids on first
visit), and by email domain (`email_domains`), per app. Every writer of
that file inside the container -- the desktop's injection and the gateway's
email-grant upgrade -- holds a `flock` on `share_grants.toml.lock` around its
write. Beside the grants document, and written with every grants write, the
desktop keeps `data/.secrets/share_identities.json`: the email and display
name each granted account id was resolved from (`{"version": 1,
"identities": {"<user_id>": {"email", "display_name"}}}`), which the
workspace shell's roster falls back to for naming a grantee who has not
arrived yet, since the grants document holds ids alone. The desktop is its
only writer. The grants document and the identities beside it outlive the
publication: unpublishing removes `share.env` and the gateway's status file
and leaves both in place, so the next publish admits the same people.
Unlinking the workspace from its account removes all four files. Services
learn who is asking from the
`X-Imbue-Identity` header on each request (see the Imbue Studio design
doc); nothing about the owner is written into the workspace as a file.

## An app's repositories

An app the workspace's agent built or installed is developed inside the workspace repository, in its one
directory under `system/apps/`. It can also have up to two repositories of its own on GitHub, which serve
different purposes:

- The **dev repository**, `<name>-dev`, is private and holds the app's history. It is kept in step with
  the app's directory automatically while GitHub sync is enabled. It has had no secret scan and carries the
  app's real commit messages, so it is shared only by giving particular people access to it.
- The **published repository**, named after the app, is public. It receives one filtered, scanned commit
  per published version, and only when the user explicitly publishes. It is what another workspace installs
  the app from.

The app's record (`system/config/apps/<name>.toml`) names both. A published repository's URL is what an
"Open in Imbue Studio" link carries (`imbue-studio://install?git_url=...`, see
[the desktop app's deep links](../desktop-app.md#deeplinks-imbue-studio)): Imbue Studio then creates a new
workspace from the default template and installs the app into it, or installs it into a workspace the user
already has, by running `uv run --no-sync app-install install <url>` there.

## Sandboxed runtime on remote workspaces

Remote (imbue_cloud) workspaces run their container under gVisor (`runsc`, a
user-space kernel between the container and the VM's kernel; `uname -r` inside
the container reports `4.19.0-gvisor`), with `/run` and `/tmp` on tmpfs.
`/tmp` is held in memory and capped at an eighth of the VM's RAM (a little
under 1 GiB on the default machine): a write past the cap fails with "No space
left on device" rather than taking the workspace down, so large throwaway files
belong on disk under `/var/tmp` (outside the backup), not in `/tmp`.
Software that needs ptrace tooling (`strace`, `gdb` attach, `perf`), eBPF,
FUSE, `io_uring`, nested container runtimes, or unusual `ioctl`s does not work
inside the sandbox, and filesystem-metadata-heavy operations (`find`, `tar`,
`git status` over large trees) are several times slower than on a plain kernel.
The template's `CLAUDE.md` / `AGENTS.md` tell the agent the same.

## How apps register ports

Apps call `system/scripts/forward_port.py` on startup to register their ports. An app with
an `app.toml` manifest registers through `--manifest` and takes its name from the manifest;
`--name` names a row that has no manifest of its own (an extra origin-label row of a
multi-port app, or a hand-written block):

```bash
python3 system/scripts/forward_port.py --manifest system/apps/web/app.toml --url http://localhost:8000
python3 system/scripts/forward_port.py --url http://localhost:8001 --name web-admin
python3 system/scripts/forward_port.py --remove --name old-app
```

The app watcher service monitors `apps.toml` and writes service events to `events/services/events.jsonl` for the desktop client to discover. (Share registration happens on the Imbue Studio side when the user publishes the workspace -- not in the watcher.)
