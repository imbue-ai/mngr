<!-- This file is auto-generated. Do not edit directly. -->
<!-- To modify, edit the command's help metadata and run: uv run python scripts/make_cli_docs.py -->

# mngr forward

**Synopsis:**

```text
mngr forward [--service NAME | --forward-port REMOTE_PORT] [OPTIONS]
```

Forward web traffic to workspaces via <host-id>.localhost origins [experimental].

Runs a local HTTP/WS proxy that serves
``[<service>.]<host-id>.localhost:<port>/*`` and byte-forwards each request to
the matching backend: the bare origin goes to the configured backend (a
service URL discovered via ``mngr observe``/``mngr event``, or a fixed remote
port), and ``<service>.`` origins go to that agent-registered service. Remote
agents are reached via SSH tunnels.

Authentication uses a one-time login URL printed on stderr; in subprocess
mode the same URL is also emitted on stdout as a JSONL ``login_url`` event.
Browser sessions survive SIGHUP-driven observe restarts because the cookie
signing key is persisted to disk under ``$MNGR_HOST_DIR/plugin/forward/``.

**Usage:**

```text
mngr forward [OPTIONS]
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
| `--host` | text | Bind host | `127.0.0.1` |
| `--port` | integer | Bind port. When omitted, the server tries 8421 and falls back to an OS-assigned port if it is already in use. When supplied explicitly, the server binds exactly that port and fails if it is unavailable. | None |
| `--service` | text | Service name to forward (e.g. 'system_interface') | None |
| `--forward-port` | integer | Forward to a fixed remote port on the agent's host (manual mode). Mutually exclusive with --service. | None |
| `--reverse` | text | Reverse tunnel pair REMOTE:LOCAL. Repeatable. REMOTE may be 0 (sshd-assigned). | None |
| `--no-observe` | boolean | Do not spawn `mngr observe` / `mngr event`; take a single `mngr list` snapshot instead. Requires --forward-port. | `False` |
| `--observe-via-file` | boolean | Do not spawn `mngr observe`; instead tail the shared discovery events file written by another `mngr observe --discovery-only` (e.g. the one `mngr latchkey forward` runs). Per-agent `mngr event` streams are still spawned. Mutually exclusive with --no-observe. | `False` |
| `--on-error` | choice (`abort` &#x7C; `continue`) | What to do when a provider errors during the `--no-observe` `mngr list` snapshot (both the startup snapshot and SIGHUP re-snapshots): abort (fail fast, the default) or continue (tolerate unauthenticated/unreachable providers and forward the agents the healthy providers reported). Has no effect in the observe / --observe-via-file modes, which always tolerate provider errors. | `abort` |
| `--agent-include` | text | CEL expression to include agents (repeatable). Default: include every discovered agent. | None |
| `--agent-exclude` | text | CEL expression to exclude agents (repeatable). | None |
| `--event-include` | text | CEL expression to include `mngr event` source streams (repeatable). | None |
| `--event-exclude` | text | CEL expression to exclude `mngr event` source streams (repeatable). | None |
| `--preauth-cookie` | text | Pre-shared cookie value accepted in lieu of an OTP-issued cookie. | None |
| `--open-browser`, `--no-open-browser` | boolean | Open the printed login URL in the system browser. | `False` |
| `--allow-host-loopback` | boolean | Permit dialing host loopback (localhost / 127.0.0.0/8 / ::1) when an agent's registered URL is loopback and no SSH tunnel exists. Off by default: any agent whose SSH info hasn't been published returns a 502 instead of silently serving whatever else is bound to that port on the host. Pass this flag only for setups that intentionally run agents directly on the host. | `False` |
| `--use-http2` | boolean | Terminate TLS and negotiate HTTP/2 (via ALPN) instead of serving plain HTTP/1.1. Removes Chromium's ~6-connection-per-origin ceiling for the workspace UI. Server leaf certs are minted per startup from a persistent local CA under the plugin state dir; trust the CA once via --trust-ca to browse without cert warnings (the Imbue Studio desktop app trusts programmatically and needs no install). | `False` |
| `--browser-bridge-token` | text | Opaque spawn-time secret enabling the /_bridge route: a host application 302s an already-authenticated browser to /_bridge?token=...&next=... to obtain the bare-origin session cookie without consuming an OTP. | None |
| `--embedder-origin` | text | Origin (scheme://host[:port]) allowed to embed workspace content in an iframe. Repeatable. Without it, the appended frame-ancestors policy denies all external embedding ('self' + the workspace's own origin family only). | None |
| `--isolate-default-service-origin` | boolean | Send 'Origin-Agent-Cluster: ?1' on every response from the origins the --service backend is served on (the bare agent origin and the service's own label), the pages the proxy answers itself included. A browser that honors it keeps that service's pages in a process of their own, apart from the agent's other service origins they frame. Requires --service. | `False` |
| `--request-headers-file` | text | Path to a JSON file of headers to stamp onto every forwarded request and WebSocket handshake: an object mapping agent ids (agent-<hex>) to {header name: value} objects, with the key '*' holding the headers for every agent not listed. Every header the file names anywhere is first deleted from the inbound request, so a page cannot forge one. Re-read whenever the file changes; without the flag nothing is stripped or stamped. | None |
| `--trust-ca` | boolean | Install the plugin's persistent local CA into this platform's trust stores (macOS login keychain / Linux per-user NSS) so plain browsers accept the proxy's TLS, then exit. One-time, user-consented; intended for the local browser testing/dev surface. | `False` |

## Examples

**Forward system_interface for every workspace agent**

```bash
$ mngr forward --service system_interface
```

**Manual mode against a fixed port**

```bash
$ mngr forward --no-observe --forward-port 8080
```

**Tail a shared discovery log instead of spawning observe**

```bash
$ mngr forward --service system_interface --observe-via-file
```

**Set up reverse tunnels**

```bash
$ mngr forward --service system_interface --reverse 8420:8420
```

**Filter to a single label set**

```bash
$ mngr forward --service system_interface --agent-include 'has(agent.labels.is_primary)'
```
