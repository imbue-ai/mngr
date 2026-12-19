# Imbue Studio

Run persistent, autonomous AI agents with web access and global forwarding.

## Overview

Imbue Studio creates and manages persistent Claude agents running in Docker containers. Each agent gets:

- A local web interface accessible through the desktop client
- Optional workspace sharing over a self-hosted relay, with TLS terminated inside the workspace
- Apps (terminal, etc.) and background services supervised by supervisord
- The ability to expose app ports via both local and global URLs

## Getting started

Imbue Studio ships as a desktop app (Electron, packaged via ToDesktop; see
[docs/desktop-app.md](./docs/desktop-app.md)).

To run it from source, follow the setup guide
**[docs/dev-setup.md](./docs/dev-setup.md)**. On Linux one script installs
the prerequisites (Docker, uv, the pinned Node and pnpm) and launches the app;
on macOS you install those once and run `apps/minds/scripts/start-desktop.sh`.
Run from source, the app targets production and needs nothing exported. You
create your first agent in the app's window, which opens already signed in. The
guide's Imbue-internal section covers developing against a dev env (Vault,
Modal, GNU rsync, the `minds-dev-workflow` skill), none of which a public
contributor needs.

## How it works

1. The **desktop client** (`minds run`) runs locally and provides:
   - Authentication via one-time login codes
   - A web UI for creating agents from template repositories
   - Reverse proxying to agent web servers (HTTP + WebSocket)
   - A servers page showing local and shared URLs per agent
   - Controls for publishing a workspace on a self-hosted relay, and for granting who may open it

2. **Agents** are created from template repositories (like [default-workspace-template](https://github.com/imbue-ai/default-workspace-template)) using `mngr create`. The template's `.mngr/settings.toml` drives all configuration.

3. Inside each minds container, the "primary" agent (`system-services`) runs only the bootstrap and background services -- it is a plain `command`-type agent whose window-0 command is `sleep infinity`, so no claude is ever involved. The user's chat agents are separate `mngr` agents created on demand: a workspace created through the desktop UI opens on its provider page and then on its own first conversation in the main chat, whose first agent is launched by leaving that page with a provider connected, or by the first message sent in the chat when nothing has launched one yet (further chats start from the desktop's launcher), and each chat binds to a provider account -- a folder under `~/.minds/accounts` in the container, minted by the sign-in flow -- when it is created (the credential rides `mngr create`'s own flags, so claude chats point at their account via a per-agent `CLAUDE_CONFIG_DIR` in the agent's env file, and other harnesses follow a credential symlink in the agent's state directory). Destroying chat agents does not affect services; the services agent is hidden from the UI agent list (it carries `is_primary=true`) and protected against direct destroy.

4. Inside the services agent's Docker container:
   - The bootstrap (`.venv/bin/bootstrap`, started after a `--frozen` sync) runs first-boot setup and then execs `supervisord -n`, which supervises the background services declared as `[program:*]` sections in `supervisord.conf`, or in the drop-in files its `[include]` glob pulls in
   - Apps register their ports via `system/scripts/forward_port.py` into `data/.state/apps.toml`
   - An **app watcher** service monitors `apps.toml` and writes server events to `events.jsonl` for discovery
   - A **share-gateway** service watches `data/.secrets/share.env` for relay materials and runs the workspace's share stack (relay tunnel + in-workspace TLS) while the workspace is published

## Learn more

- [Architecture and design](./docs/design.md)
- [Backup retention for destroyed workspaces](./docs/backup-retention.md)
- [Desktop client internals](./imbue/minds/desktop_client/README.md)
- [Glossary of key concepts](./docs/workspace/glossary.md)
- [Desktop app](./docs/desktop-app.md)
- [Latchkey permissions](./docs/latchkey-permissions.md)
- [The workspace command contract](./docs/workspace-command-contract.md)
- [Behaviors](./docs/behaviors.md)

## Testing live deployments

The `apps/minds/deployment_tests/` suite exercises real deployed minds services and the deploy process itself, driven by an operator-invoked orchestrator (`just minds-test-deployment`). See [`apps/minds/deployment_tests/README.md`](./deployment_tests/README.md) for the runbook and [`specs/minds-deployment-tests.md`](../../specs/minds-deployment-tests.md) for the full design.
