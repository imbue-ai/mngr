# Provisioning

Provisioning sets up a [host](./hosts.md) before an [agent](./agents.md) starts: installing packages, creating config files, starting services.

```bash
mngr create my-agent claude     # Provisioning runs automatically
```

## Step Sources

Provisioning steps come from three sources, executed in order:

1. **Plugin defaults**: The [agent type's](./agent_types.md) plugin defines required setup (e.g., installing Node.js for Claude)
2. **User commands**: Flags like `--extra-provision-command`, `--upload-file`, etc. for the `mngr create` command
3. **Devcontainer hooks** [future]: If using a devcontainer, its lifecycle hooks (`onCreateCommand`, etc.) run as part of provisioning

## Custom steps

Add your own provisioning steps when creating an agent:

```bash
mngr create my-agent claude --extra-provision-command "pip install pandas"
mngr create my-agent claude --upload-file ./config.json:/app/config.json
```

These run after plugin defaults but before the agent starts.

An upload can name the permissions its file is written with, as three or four octal digits after a second colon. A file that holds a credential is then never on the host readable by anyone but its owner, and digits there that are no such mode (`0800`, `0o600`) are refused:

```bash
mngr create my-agent claude --upload-file ./token.json:/app/token.json:0600
```

Provisioning is designed to be idempotent--the underlying tool ([pyinfra](https://pyinfra.com/)) [future] and built-in plugins can safely run multiple times without breaking anything. Currently pyinfra is only used as a transport layer, not for idempotent package/file management.

## Plugin provisioning implementation details

For implementation details about package version checking, cross-platform installation, and plugin ordering during provisioning, see the [provisioning spec](../../future_specs/provisioning.md).
