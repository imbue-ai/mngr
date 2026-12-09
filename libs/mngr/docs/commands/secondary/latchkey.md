<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr latchkey

**Synopsis:**

```text
mngr latchkey <subcommand> [OPTIONS]
```

Latchkey gateway lifecycle and per-agent setup [experimental].

Wires the shared Latchkey gateway and per-agent permissions
without requiring the Imbue Studio desktop app. Run ``mngr latchkey forward``
once at startup, then call ``mngr latchkey create-agent-env`` /
``mngr latchkey link-permissions`` per host.

Settings:

- ``[plugins.latchkey].directory`` (default ``~/.mngr/latchkey``)
- ``[plugins.latchkey].latchkey_binary`` (default ``latchkey`` on PATH)

Both are overridable via the matching ``MNGR_LATCHKEY_*`` env vars and
per-invocation ``--latchkey-directory`` / ``--latchkey-binary`` flags.

**Usage:**

```text
mngr latchkey [OPTIONS] COMMAND [ARGS]...
```
**Options:**


## mngr latchkey create-agent-env

Emit LATCHKEY_* env vars (+ opaque permissions handle) for a new agent.

Wraps :func:`imbue.mngr_latchkey.agent_setup.prepare_agent_latchkey`
in tunneled mode and emits its result as a single JSON object on stdout:

```
{
  "env": {
    "LATCHKEY_GATEWAY": "...",
    "LATCHKEY_GATEWAY_PASSWORD": "...",
    "LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE": "...",
    "LATCHKEY_DISABLE_COUNTING": "1"
  },
  "opaque_permissions_path": "..."
}
```

The example above is the desktop-gateway shape. With
``--gateway-location VPS``, the permissions-override entry is omitted and the
VPS gateway authorizes native workspace requests with its synchronized default
permissions file.

Pipe the ``env`` values into ``mngr create --host-env KEY=VALUE``
so every agent on the host inherits the same gateway wiring, then
call ``mngr latchkey link-permissions`` with the
``opaque_permissions_path`` and the canonical host id once
``mngr create`` returns it. The gateway URL is a constant: the
agent-side loopback URL (``http://127.0.0.1:1989``) for a desktop
gateway, which a running ``mngr latchkey forward`` is expected to
bridge to the desktop gateway, or the outer-host URL
(``http://host.docker.internal:1989``) for a VPS gateway, which the
agent's container reaches directly over its docker bridge. There is
no on-host (DEV) mode.

**Usage:**

```text
mngr latchkey create-agent-env [OPTIONS]
```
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
| `--gateway-location` | choice (`DESKTOP` &#x7C; `VPS`) | Location of the workspace's active gateway (desktop or VPS). | `DESKTOP` |
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Wire env vars into mngr create**

```bash
$ eval "$(mngr latchkey create-agent-env | jq -r '.env | to_entries[] | "--host-env \(.key)=\(.value)"')"
```

## mngr latchkey link-permissions

Link an opaque permissions handle to a canonical host ID.

Wraps :func:`imbue.mngr_latchkey.agent_setup.finalize_host_permissions`.
Idempotent: re-running for the same host preserves prior grants and
discards the freshly-created baseline.

**Usage:**

```text
mngr latchkey link-permissions [OPTIONS]
```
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
| `--host-id` | text | Canonical host ID returned by ``mngr create``. | None |
| `--opaque-path` | path | Opaque permissions handle emitted by ``mngr latchkey create-agent-env``. | None |
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Finalize permissions for a freshly-created host**

```bash
$ mngr latchkey link-permissions --host-id $HOST_ID --opaque-path /path/from/create-agent-env.json
```

## mngr latchkey register-agent

Register an agent on a host, granting it access to the Minds API proxy.

Wraps :func:`imbue.mngr_latchkey.agent_setup.register_agent_for_host`.
The per-host ``latchkey_permissions.json`` ships with an empty
allowed-agent enum on the first rule (the one that gates
``/minds-api-proxy/api/v1/agents/<id>/...``); this command appends
the supplied agent ID to that enum so the gateway will let that
agent through to its own ``/api/v1/agents/<id>/...`` subtree.
Idempotent: re-running for an already-registered agent is a no-op.

A host with a machine of its own (a remote host whose gateway was
provisioned from this computer) owns its policy, so that policy is read
back and adopted here first, the agent is registered on that fresh copy,
and when that changed the file it is pushed to the machine, since its
gateway enforces its own copy. A machine that cannot be read or will not
take the file still gets the agent registered in the copy here, and the
command fails saying so.

A host whose machine keeps a policy of its own is the exception: the file
here is this computer's own, so the agent is registered in it and nothing
is read from the machine or sent to it.

**Usage:**

```text
mngr latchkey register-agent [OPTIONS]
```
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
| `--host-id` | text | Canonical host ID the agent runs on. Identifies which per-host permissions file to edit. | None |
| `--agent-id` | text | Canonical agent ID to add to the host's allowed-agent enum. | None |
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Register an agent for the Minds API proxy**

```bash
$ mngr latchkey register-agent --host-id $HOST_ID --agent-id $AGENT_ID
```

## mngr latchkey set-machine-generation

Move a remote host's machine to another generation of its software.

A remote host's machine runs one of two generations of
software: the ``mngr-latchkey`` package (generation 1: a gateway under
supervisord, driven by shell commands) or the doorway (generation 2: one
process that serves agents and answers the same requests itself). The
machine records which in ``/etc/mngr-machine/generation``, and every
provisioning pass installs the software of the generation it finds there.

This command marks the machine as the generation given and then provisions
it, so the software changes with the command. The move keeps the machine's
key, its gateway's password and its credential store. A doorway rewrites the
machine's policy as it starts, in format 2: the grants for the user's
computers leave it for ``device_grants_before_split.json``. A running ``mngr latchkey forward`` that drives the
machine follows it without being told, because every command it sends reads
the generation. One that left the machine alone, having no doorway package
for a machine marked generation 2, looks at it again when it is restarted or
the host stops and starts.

A machine whose container reaches the gateway over the reverse tunnel is not
moved to the doorway, which has no tunnel. Moving a machine to the doorway
needs the doorway's installer (--doorway-package-directory), which installs
the doorway as a provisioning pass does: a package built beside the installer
when there is one and --doorway-repository is dev, and otherwise the version
--doorway-channel names in the apt repository --doorway-repository names.

A machine is not moved back to the ``mngr-latchkey`` package once its doorway
has rewritten its policy in the format a machine keeps from then on (format
2), which that package's side does not read. A machine that was moved back is
moved to the doorway again by the next provisioning pass of any forward that
holds the doorway's installer, which every packaged app's does.

This command is for moving one machine by hand.

**Usage:**

```text
mngr latchkey set-machine-generation [OPTIONS]
```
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
| `--host-id` | text | Canonical mngr host id (``host-<32 hex>``) of the host whose machine is moved. | None |
| `--agent-id` | text | Canonical mngr agent id (``agent-<32 hex>``) of an agent on that host, which names its provider. | None |
| `--generation` | integer range | The generation of software the machine is to run: 1 for the ``mngr-latchkey`` package (a gateway driven by shell commands), 2 for the doorway. | None |
| `--doorway-package-directory` | path | The directory holding the doorway's installer for a machine, and any package built beside it, which is installed only with --doorway-repository dev. Required to move a machine to generation 2. | None |
| `--doorway-repository` | choice (`release` &#x7C; `dev`) | The apt repository a machine that runs the doorway is set to follow, and takes the doorway from when it is given no package: Imbue's releases, or its development builds. A package that --doorway-package-directory holds is given to a machine only with 'dev'; with 'release' it is left alone, with a warning. | `release` |
| `--doorway-channel` | choice (`stable` &#x7C; `beta` &#x7C; `alpha`) | The release channel a machine that runs the doorway is set to follow in that repository: the suite its apt source names, which it installs from, and follows until its workspace's update names another. A machine that already holds an apt source for the doorway keeps it, and one whose repository apt cannot read is given none. | `stable` |
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Move a machine to the doorway**

```bash
$ mngr latchkey set-machine-generation --host-id $HOST_ID --agent-id $AGENT_ID --generation 2 --doorway-package-directory libs/doorway/dist-package
```

**Take a machine back to the mngr-latchkey package**

```bash
$ mngr latchkey set-machine-generation --host-id $HOST_ID --agent-id $AGENT_ID --generation 1
```

## mngr latchkey forward

Run the shared Latchkey gateway and wire a gateway into every discovered agent.

Long-running foreground process that:

1. Initializes the configured ``Latchkey`` (version-checks the binary and
   writes the bundled service registrations into latchkey's ``config.json``),
   and installs the latchkey plugins this build pins into the latchkey
   directory, downloading each one once per pinned commit.
2. Eagerly spawns the shared ``latchkey gateway`` subprocess and
   supervises it: a background health check respawns it (reusing its
   original port) if the subprocess dies mid-session, so a crashed
   gateway does not silently take agent traffic down.
3. Spawns ``mngr observe --discovery-only --quiet`` and exposes exactly
   one gateway at each agent's fixed URL: the desktop gateway,
   reverse-tunneled onto the loopback of a local agent's host, or the VPS
   gateway, which a remote agent's container reaches over its docker bridge as
   ``host.docker.internal`` and which forwards the extension routes Imbue Studio
   owns back to the user's desktops over a VPS-loopback tunnel of each
   desktop's own. Every discovery cycle, this computer announces itself to
   each such machine under its device id (``--device-id``), with the port
   its tunnel holds there; a machine lists the desktops it has heard from on
   the gateway's ``/devices`` route.
4. On agent destruction, drops that agent's reverse tunnel.
5. On SIGINT/SIGTERM, terminates the observe subprocess, all reverse
   tunnels, *and* the shared gateway. The coupled-lifetime semantics
   are intentional: any agents still alive when this process exits
   will lose their gateway endpoint until the next ``mngr latchkey
   forward`` is started.
6. On SIGHUP, bounces only the ``mngr observe`` child (the gateway and
   every reverse tunnel stay up) so a provider-set change made by an
   embedder takes effect without a full restart.

With ``--gateway-port`` the gateway is the caller's, which has prepared the
latchkey directory for it: this command installs no plugin (step 1), spawns
and supervises no gateway (step 2) and terminates none (step 5). It records
the port it was given and wires that gateway into every discovered agent.

With ``--signed-listener-port`` as well, that gateway is a doorway with a
signed listener on the port given. Every agent that reaches the gateway
through a reverse tunnel then gets a second one beside it, from port 1990 of
its own loopback to that port, set up and removed with the first.

No filtering flags: every discovered agent gets its gateway wired. The
plugin emits stderr-only logs; stdout stays empty for the lifetime of
the process.

**Usage:**

```text
mngr latchkey forward [OPTIONS]
```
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
| `--mngr-binary` | text | Path to the mngr binary used to spawn the underlying ``mngr observe`` subprocess. | `mngr` |
| `--device-id` | text | The id this computer announces itself to remote hosts' machines under, so an agent can tell the user's desktops apart. Falls back to $MNGR_LATCHKEY_DEVICE_ID, then to the mngr local host id. | None |
| `--parent-pid` | integer | Exit when this process is gone. An embedder that spawns the forward as a child passes its own pid, so a forward never outlives the app that started it. Without it the forward runs until signalled. | None |
| `--gateway-port` | integer range | The loopback port of a gateway the caller runs over this latchkey directory, and has prepared the directory for. The forward then starts, watches and stops no gateway of its own, migrates nothing and installs no plugin: it records the port and wires it into every discovered agent. | None |
| `--signed-listener-port` | integer range | The loopback port of the signed listener of the doorway the caller runs as the gateway of --gateway-port. The forward then keeps a second reverse tunnel in every agent that gateway serves, from port 1990 of the agent's loopback to this port. Without it no signed listener is wired into any agent. | None |
| `--doorway-package-directory` | path | The directory holding what installs the doorway on a machine: the doorway's installer, a manifest, and a .deb for each architecture a package was built for. A remote host's machine that runs the doorway is installed from it: with the .deb for its architecture on every pass when --doorway-repository is dev, and otherwise, or when the directory holds no .deb, from the apt repository, once. Without it such a machine is left alone. | None |
| `--doorway-repository` | choice (`release` &#x7C; `dev`) | The apt repository a machine that runs the doorway is set to follow, and takes the doorway from when it is given no package: Imbue's releases, or its development builds. A package that --doorway-package-directory holds is given to a machine only with 'dev'; with 'release' it is left alone, with a warning. | `release` |
| `--doorway-channel` | choice (`stable` &#x7C; `beta` &#x7C; `alpha`) | The release channel a machine that runs the doorway is set to follow in that repository: the suite its apt source names, which it installs from, and follows until its workspace's update names another. A machine that already holds an apt source for the doorway keeps it, and one whose repository apt cannot read is given none. | `stable` |
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Run with defaults**

```bash
$ mngr latchkey forward
```

**Use a bundled latchkey binary**

```bash
$ mngr latchkey forward --latchkey-binary /opt/latchkey/bin/latchkey
```

## mngr latchkey admin-jwt

Mint a wildcard ``permissions-override`` JWT for the shared gateway.

Materializes the admin permissions file at
``<plugin_data_dir>/latchkey_admin_permissions.json`` (idempotent --
an existing file is reused as-is) and mints a JWT signed for that
path via ``latchkey gateway create-jwt --no-validate``. The JWT is
printed on stdout as a single line.

The returned token unlocks every service and every extension
endpoint reachable through the gateway, so treat it like a root
credential and pass it as the
``X-Latchkey-Gateway-Permissions-Override`` header to gateway
requests that need wildcard access (e.g. the Imbue Studio desktop client
streaming pending permission requests from the
``permission-requests`` extension).

**Usage:**

```text
mngr latchkey admin-jwt [OPTIONS]
```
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
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Capture into a shell variable**

```bash
$ ADMIN_JWT=$(mngr latchkey admin-jwt)
```

## mngr latchkey gateway-info

Print the running shared gateway's URL + password as JSON.

Reads the supervised ``mngr latchkey forward`` record
to discover the bound gateway port and derives the gateway password
locally (via ``latchkey gateway create-jwt`` against a sentinel path,
the same way :meth:`Latchkey.derive_gateway_password` does in
Python). Emits a single JSON object on stdout:

```
{
  "url": "http://127.0.0.1:32867",
  "password": "<sha256-of-derived-jwt>"
}
```

Fails with a non-zero exit when no supervisor is running for the
active latchkey directory, or when the supervisor has not yet
stamped its bound gateway port onto its on-disk record (i.e. the
supervisor is still in its startup window).

The password is intentionally NOT persisted on disk; this command
is the supported way to retrieve it without writing your own
Python integration.

**Usage:**

```text
mngr latchkey gateway-info [OPTIONS]
```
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
| `--latchkey-binary` | text | Path to the upstream ``latchkey`` CLI. Falls back to $MNGR_LATCHKEY_BINARY, then ``[plugins.latchkey].latchkey_binary`` in settings.toml, then 'latchkey' on PATH. | None |
| `--latchkey-directory` | path | Root directory for ``LATCHKEY_DIRECTORY`` and the plugin's ``mngr_latchkey/`` metadata subtree. Falls back to $MNGR_LATCHKEY_DIRECTORY, then ``[plugins.latchkey].directory`` in settings.toml, then '~/.mngr/latchkey'. | None |


## Examples

**Capture into shell variables**

```bash
$ eval "$(mngr latchkey gateway-info | jq -r '@text "GATEWAY_URL=\(.url); GATEWAY_PASSWORD=\(.password)"')"
```

## Examples

**Inspect available subcommands**

```bash
$ mngr latchkey --help
```

**Start the supervisor**

```bash
$ mngr latchkey forward
```
