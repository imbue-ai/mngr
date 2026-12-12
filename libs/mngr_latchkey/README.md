# mngr-latchkey

Latchkey gateway management for [mngr](https://github.com/imbue-ai/mngr).

This package owns the lifecycle of a single shared `latchkey gateway`
subprocess and the per-agent state that points the gateway at each
agent's own permissions file. It ships both as a Python library
and as a `mngr` CLI plugin that registers the `mngr latchkey`
command group.

## CLI

Once `imbue-mngr-latchkey` is installed, `mngr` discovers the plugin
via the standard entry-point mechanism and exposes:

```
mngr latchkey forward            # long-running supervisor: gateway + reverse tunnels
mngr latchkey create-agent-env   # emit LATCHKEY_* env vars + opaque permissions handle as JSON
mngr latchkey link-permissions   # swing the opaque handle's symlink to the canonical host path
mngr latchkey register-agent     # register an agent so it can reach the Minds API proxy
mngr latchkey set-machine-generation  # move a remote host's machine between the gateway package and the doorway
mngr latchkey admin-jwt          # mint a wildcard permissions-override JWT for the gateway
mngr latchkey gateway-info       # print the running gateway's URL + listen password as JSON
```

`mngr latchkey forward` spawns the shared gateway eagerly on startup
and stops it on `SIGINT`/`SIGTERM` (coupled lifetime). It announces this
computer to every remote host's machine under a device id (`--device-id`, or
`MNGR_LATCHKEY_DEVICE_ID`, falling back to the mngr local host id; an embedder
such as the desktop app passes its own device id), which is how a workspace
tells the user's desktops apart (see [Desktops](#desktops)). With
`--parent-pid <pid>` it also exits on its own once that process is gone: an
embedder that runs the forward as a child passes its own pid, so a forward
never outlives the app that started it, even when the app crashes instead of
stopping it. Any in-flight agents lose their gateway endpoint until the next
`mngr latchkey forward` is started; the per-host permissions files survive
across restarts.

While running, the supervisor also health-checks the shared gateway
subprocess: if it dies mid-session it is respawned on its original
port (so agent reverse tunnels and the published gateway port stay
valid), rather than leaving agent traffic silently broken until the
supervisor itself is restarted.

An embedder can run the gateway itself, in which case the forward is told so
with `--gateway-port <port>`. Imbue Studio does this when it runs the
[doorway](../doorway/README.md) in the gateway's place. The forward then
starts, watches and stops no gateway, migrates no policy and installs no
plugin: it records the port and wires it into every discovered agent. Whoever
runs the gateway prepares the latchkey directory for it first
(`imbue.mngr_latchkey.gateway_preparation.prepare_desktop_gateway_directory`).

`--signed-listener-port <port>` goes with `--gateway-port`, for a gateway that
is a doorway: it names the loopback port of that doorway's signed listener,
the one that serves the owner's operations to a client that signs its
requests. Every agent the forward wires to the caller's gateway through a
reverse tunnel then gets a second one beside it, from port 1990 of the agent's
own loopback (`AGENT_SIDE_SIGNED_LISTENER_PORT`) to the port given. The second
tunnel carries the agent's tag as the first does, so it is set up and removed
with it: on a stop, on destruction, and when a cycle that wired an agent to
this computer's gateway is followed by one that finds the agent's host has a
machine of its own. A host with a machine of its own gets no such tunnel: its
machine's doorway binds port 1990 itself. Without the flag nothing changes.

`--doorway-package-directory <dir>` names the directory holding what installs
the doorway on a machine, and `--doorway-repository <release|dev>` and
`--doorway-channel <stable|beta|alpha>` name where a machine takes the doorway
from when it is given no package from that directory (see
[Machine generations](#machine-generations)). A machine is given one only with
`--doorway-repository dev`: with `release`, which is the default, the
directory's packages are left off every machine. A pass names no version: the
newest the channel lists is what such a machine gets.

### Wiring a new agent using the CLI interface

```sh
# In one terminal, leave the supervisor running for the lifetime of the agents.
export MNGR_LATCHKEY_DIRECTORY=~/.minds/latchkey
mngr latchkey forward

# In another terminal, per host:
export MNGR_LATCHKEY_DIRECTORY=~/.minds/latchkey
mngr latchkey create-agent-env > /tmp/lk.json
OPAQUE_PATH=$(jq -r .opaque_permissions_path /tmp/lk.json)
HOST_ENV_ARGS=$(jq -r '.env | to_entries[] | "--host-env \(.key)=\(.value)"' /tmp/lk.json)

# Substitute your preferred mngr create invocation here. The latchkey
# env is passed via --host-env so every agent on the new host inherits
# the same gateway wiring.
CREATED=$(mngr create my-template $HOST_ENV_ARGS --format json)
HOST_ID=$(echo "$CREATED" | jq -r .host_id)
AGENT_ID=$(echo "$CREATED" | jq -r .agent_id)

# Finalize the opaque permissions handle: swing its symlink to the
# canonical host-keyed permissions path.
mngr latchkey link-permissions --host-id "$HOST_ID" --opaque-path "$OPAQUE_PATH"

# Register this agent for the host so it can reach the Minds API proxy.
# The baseline rule rejects every ``/minds-api-proxy/api/v1/agents/<id>/...``
# request whose ``<id>`` is not in the host's allowed-agent enum, so
# every agent that wants to call the Minds API must be registered
# here. Idempotent: re-running for an already-registered agent is a no-op.
# A host with a machine of its own (a remote host whose gateway was
# provisioned from this computer) is also handed the updated file: the
# machine owns the policy, and a registration its copy lacks is lost on the
# next read. Its policy is read back and adopted here first, so the file
# handed over carries whatever the machine gained since this computer last
# read it. The command fails if the machine cannot be read or will not take
# the file. The machine's copy carries the registered-agent list but not the
# gate rule itself, which only the desktop gateway runs (the machine forwards
# every per-agent route there), and travels without whitespace: the whole
# policy has to fit one remote command, and the list is most of it.
# For a host whose machine keeps a policy of its own (see "A machine that
# keeps a policy of its own"), the file here is this computer's own: the
# agent is registered in it, and nothing is read from the machine or sent.
mngr latchkey register-agent --host-id "$HOST_ID" --agent-id "$AGENT_ID"
```

Nothing in this package unregisters an agent on its own. An embedder that
watches a host pins the list instead:
`imbue.mngr_latchkey.agent_setup.set_registered_agents_for_host` makes a given
set exactly the host's registered agents in one write (adding and dropping as
needed; `list_registered_agent_ids_for_host` reads the set back), and Imbue
Studio calls it with the agents discovery lists on a workspace, then pushes the
file the same way a registration is pushed. Without that, a host's list only
ever grows, and a long-lived workspace ends up with a policy too large for the
one command that carries every grant and sign-in to its machine.

## Settings

```toml
[plugins.latchkey]
directory = "~/.mngr/latchkey"   # default
latchkey_binary = "latchkey"     # default; resolved via PATH
```

Both fields are overridable via the matching env vars
(`MNGR_LATCHKEY_DIRECTORY`, `MNGR_LATCHKEY_BINARY`) and per-invocation
CLI flags (`--latchkey-directory`, `--latchkey-binary`). Precedence is
CLI flag > env var > settings.toml > built-in default.

## Logs

`mngr latchkey forward` writes its logs under the plugin data directory
(`<latchkey_directory>/mngr_latchkey/`):

- `events.jsonl` -- the supervisor's **structured** log, written via the
  standard mngr/Imbue Studio JSONL sink: one flat JSON object per line with a
  nanosecond `timestamp`, `level`, `message`, and source location,
  size-rotated (rotated copies `events.jsonl.<timestamp>`, oldest
  pruned). Read this when you need to observe timing. The shared
  `latchkey gateway` subprocess's output is routed through the same log
  (each line at `DEBUG`, prefixed with `[latchkey gateway]`), so it is
  timestamped and rotated too rather than living in a separate unrotated
  file. When a gateway spawn never binds its port, the gateway's last 20
  output lines are also logged at `WARNING` (with its listen password and
  encryption key redacted), next to the bind-timeout error.

- `latchkey_forward.log` -- the raw stdout/stderr capture of the
  supervisor process. Its file descriptor is handed straight to the
  process, so it cannot be rotated mid-write; instead the supervisor is
  spawned with `--quiet`, so in steady state it logs nothing here (all
  logging goes to `events.jsonl`). This file therefore stays effectively
  empty and only ever captures rare startup-failure output (Click errors
  or a pre-logging traceback) that never reaches the structured log -- so
  it is the place to look if the supervisor dies before it starts logging.

  Each spawn appends a `<timestamp> === spawning ... ===` marker before
  handing the descriptor over. The child's own lines cannot be stamped
  from the parent (it writes to the descriptor directly), so the marker is
  what dates whatever follows it, letting a traceback here be lined up
  against the timestamped logs uploaded alongside it. Spawn time is also
  the only moment the file can safely be rotated -- no child holds the
  descriptor yet -- so an oversized capture (one left by an older build,
  or by a child crash-looping before its logging is configured) is rotated
  there, once it passes 10MB, to `latchkey_forward.log.<timestamp>`, keeping
  only the newest rotation. Without that the file is append-only for the life
  of the install, and is gzipped and re-uploaded with every bug report.

## Troubleshooting

### Two forwards for one latchkey directory

The forward is supervisor-managed, and exactly one should be running per
latchkey directory: each holds an exclusive lock on its own directory for its
whole life, so a second one for the same directory refuses to start. Forwards
for *different* directories are expected, so tell them apart by the
`--latchkey-directory` in each title:

```sh
ps -eo pid,args | grep '[m]ngr latchkey forward'
kill <stray-pid>
```

`SIGTERM` runs the supervisor's teardown, which stops its `mngr observe` child,
its reverse tunnels and the shared gateway subprocess, so killing the
supervisor leaves nothing behind to clean up by hand.

A forward an embedder started (the Imbue Studio desktop client's, say) ends
with the embedder: it is stopped on the embedder's teardown, exits on its own
once the pid it was given with `--parent-pid` is gone, and is replaced by the
embedder's next start either way. One still running after its embedder has
quit is therefore from an older build or a crash that beat its watch, and is
safe to kill as above; the next start of the embedder would do the same.

### A remote host's gateway keeps failing to wire

Every discovery cycle (30s by default) re-runs each remote host's SSH wiring
steps -- the desktop-to-VPS tunnel, the desktop-gateway reverse tunnel, and VPS
gateway provisioning -- until they succeed, so a transient failure (a
connection reset, a dead transport, a handshake blip, an authentication
timeout, a host that is not answering yet -- whether its SYN is dropped,
refused, or has no route from this computer -- or a provider that cannot reach
its own backend while opening the host, such as Imbue Cloud while this
computer's DNS briefly fails) heals by itself and is only logged
at `INFO` the first time and `DEBUG` on later cycles. A host that keeps failing that way for
`TRANSIENT_FAILURE_REPORT_THRESHOLD` (10) consecutive cycles while reporting as
running is logged once at `ERROR` with a traceback (which is what reaches
Sentry), then retried quietly until it succeeds, at which point a new outage
would report afresh. The host stopping (or reporting `UNAUTHENTICATED`) also
ends the streak, so failures before and after a restart are two separate
outages. Failures that retrying cannot fix -- trust material missing
on this computer, provider credentials missing or refused, a rejected key, a
malformed file -- are logged at `ERROR`
immediately.

A remote host that is restored onto new coordinates by anyone other than this
computer (an operator migration, a start from another device, a watchdog
re-drive) keeps its host id while its VM, address and ports all change. The
supervisor follows it within one discovery cycle: the container endpoint
discovery reports each cycle is compared against the one the host's gateway
route was resolved for, and a change drops the cached route, refreshes the
provider's host listing, removes the desktop-to-VPS tunnel to the old endpoint,
and re-runs the (idempotent) VPS gateway provisioning, since the VM may have
been recreated without what an earlier pass left on it. A desktop-to-VPS tunnel failure also stops the
cached route being reused, so a move the comparison did not see still
re-resolves on the next cycle instead of streaking against a dead endpoint; the
route stays cached as the comparison's baseline, since a migration usually
announces itself as exactly this failure before discovery reports the new
coordinates. This happens once per failure episode: the route re-resolved after
the failure stays in use while the tunnel keeps failing, so the provider's
listing is not re-read once per agent per cycle, and only a tunnel to the host
that succeeds again lets a later failure re-resolve it. A failure of this
computer's own end of the tunnel (trust material missing on disk, a socket it
could not bind) says nothing about the host and keeps the route in use.

## Error reporting (Sentry)

`mngr latchkey forward` can report errors to Sentry. It is **off by default** and
configured entirely via `MNGR_LATCHKEY_SENTRY_*` environment variables (the
`MNGR_LATCHKEY_` prefix distinguishes `mngr latchkey` from the upstream core
`latchkey` project). The supervisor owns no Sentry project / environment
definitions: it receives concrete values as strings, which the embedder resolves
and passes in.

The **infrastructure** (which project, how the build is tagged) is snapshotted
into the daemon's environment when it is spawned:

- `MNGR_LATCHKEY_SENTRY_DSN` -- the Sentry DSN to report to.
- `MNGR_LATCHKEY_SENTRY_ENVIRONMENT` -- the Sentry environment label (e.g.
  `production`, `staging`, `development`).
- `MNGR_LATCHKEY_SENTRY_RELEASE` / `MNGR_LATCHKEY_SENTRY_GIT_SHA` -- the release
  version and git SHA events are tagged with.
- `MNGR_LATCHKEY_SENTRY_S3_BUCKET` -- the S3 bucket to upload the supervisor's
  logs (`events.jsonl`, rotated copies, `latchkey_forward.log`) and a captured
  traceback to. Empty / unset means there is no bucket, so nothing is uploaded.

Sentry initializes whenever `DSN`, `ENVIRONMENT`, `RELEASE`, and `GIT_SHA` are all
present (run standalone without them, it simply does nothing). They are required
together: the supervisor has no fallback of its own.

The **consent** -- whether to send reports at all (log/traceback attachments ride
along with reports) -- is read live, not snapshotted, so the embedder can toggle
it on a running daemon without respawning it:

- `MNGR_LATCHKEY_SENTRY_CONSENT_FILE` -- path to a JSON file
  (`{"report_unexpected_errors": bool}`) that the embedder writes and rewrites
  whenever the user changes their consent. The daemon reads it on every event, so
  a grant/revoke takes effect immediately. An absent/unreadable file means
  reporting is off.

Events are tagged with the `mngr-latchkey-forward` service name so they are
distinguishable from other Imbue Python processes that report to the same
projects. When the Imbue Studio desktop client spawns the supervisor it sets all of
these automatically -- resolving the DSN / environment / bucket from its own
Sentry settings and maintaining the consent file from the user's error-reporting
settings.

## Desktop egress

Some destinations block the datacenter IP ranges a remote workspace's VPS sits
in, so a request to them is only accepted when it leaves from the user's own
computer. Desktop egress sends a remote workspace's requests to a chosen
service out through one of the user's computers. The workspace does nothing
different: it calls its gateway as usual, and the machine's gateway decides per
request where the request leaves from, following the service's **route**: the
places to try, in order.

A request to a service whose route starts at a desktop takes these steps:

1. The workspace sends the request to the machine's gateway (on the VPS).
2. The machine's gateway runs its permission check, including the per-account
   rules, and injects the credentials from the machine's own store. It names
   the service it matched the request to in the request header
   `X-Latchkey-Matched-Service`.
3. The machine's gateway runs curl through the curl router
   (`LATCHKEY_CURL`). The router looks up the matched service in the rules
   file, finds its route, removes the `X-Latchkey-Matched-Service` header, and
   sends the request to the gateway of the first desktop on the route that it
   can reach, over that desktop's reverse tunnel, with a header asking the
   desktop gateway to inject no credentials. It knows the desktops from the
   records the forwarding extension reads (see [Desktops](#desktops),
   `LATCHKEY_EXTENSION_DEVICES_DIR`), and authenticates with the gateway
   password and the permissions-override JWT for this host that the record
   carries. A route may end at the machine itself, in which case the router
   makes the request directly when no desktop before it can be reached.
4. The desktop gateway runs its own permission check, then makes the request
   to the third party from the user's computer.

Credentials never leave the machine's store for this: they are injected on the
machine, and the desktop only forwards.

### The rules file

`~/.latchkey/proxyRules.json` on the machine gives services their routes. It
is one JSON object. Each key is a latchkey service name, and its value is the
service's route: a list of hops, tried in order.

```json
{
  "github": ["host-3f9c"],
  "slack": ["host-3f9c", "host-81d2", "self"]
}
```

A hop is one of:

- a desktop's device id: that desktop (see [Desktops](#desktops)). Every
  desktop a route sends requests to is named this way: no hop stands for
  whichever desktop happens to be connected;
- `self`: the machine itself, which makes the request directly. It is always
  there to do so, so nothing after it would ever be tried, and it is only
  valid as the last hop.

So `["host-a"]` sends the service's requests through one desktop,
`["host-a", "host-b"]` tries one desktop and then another, and
`["host-a", "self"]` tries a desktop and falls back to the machine. A route
names no place twice, and one without `self` fails the request when none of
its desktops can be reached.

A service the file does not name has the route `["self"]`: the machine makes
its requests itself. That route is never written out, so the file names only
the services that go anywhere else.

- The router does not match URLs itself. Latchkey states which service it
  matched a request to in the request header `X-Latchkey-Matched-Service`, and
  the router looks that name up in the file. Latchkey sets the header only on
  a request it injected credentials into, so a request it injected nothing
  into always leaves from the machine.
- Latchkey sets that header only with its diagnostic headers turned on. The
  package's `gateway-run` script exports `LATCHKEY_DIAGNOSTIC_HEADERS=1` for
  that.
- Latchkey puts its header ahead of the caller's arguments and leaves a header
  of the same name that the caller supplied in place. The router reads the
  first occurrence, which is latchkey's, and removes every occurrence before
  curl runs.
- Every catalog service can be given a route, including the ones whose URLs
  latchkey matches by regular expression, such as GitHub and AWS.
- A URL can belong to several services. The Google Drive files API, for
  example, is shared by Google Drive, Google Docs and Google Sheets. Latchkey
  reports the service whose credentials it used, so a route for `google-docs`
  does not apply to a request that latchkey served with `google-drive`
  credentials.
- The package's `gateway-run` script creates the file as `{}` when the machine
  has none, and exports its path as `LATCHKEY_DESKTOP_PROXY_CONFIG`. The router fails
  every request when that variable names a missing file, which is why the
  script that exports the variable also creates the file.
- The router reads the file on every request, so an edit takes effect without
  restarting the gateway.

The file used to hold a boolean per service, `true` sending the service's
requests to the most recently announced desktop. A file still in that shape
names no desktops, so a `true` in it is read as the desktops that hold a
[device-gated rule](#the-device-gated-rule) for every scope of the service, in
the order the host's permissions file lists them
(`desktop_egress_route_from_grants`), and as `["self"]` when there is none. A
`false` is read like a service the file does not name. Such a file is
rewritten as routes by the first route change made for its host.

This needs latchkey 3.15.0 or later, which added `LATCHKEY_DIAGNOSTIC_HEADERS`,
and latchkey-curl-shims v0.6.0 or later, the first release whose router reads
routes. Latchkey 3.28.0 and later hand curl its arguments in a config file
(`curl --config /dev/fd/3`), which the router reads from v0.8.0 on; an older
router sees no URL or header in such a call and sends every request to the
system curl. The router tries a route's hops in order and sends the request to the
first one that is satisfied. A desktop satisfies its hop when its
[device record](#desktops) was touched in the last three minutes, and `self`
always does. The request is sent once: a failure at the desktop it went to is
a failed request, not a reason to try the next hop. A `true` in a file still
in the old shape goes to the most recently announced desktop whose record is
that fresh.

This computer keeps a copy of the file at
`<latchkey_directory>/mngr_latchkey/hosts/<host_id>/proxyRules.json`, handled
like its copy of the host's permissions file:

- `MachineCredentials.refresh` reads the machine's file in the same
  `read-state` as the credentials and the policy, and adopts it. The machine always
  wins. When the machine has no file, the copy here is removed. Unlike the
  policy, the machine is never seeded from the copy here.
- `read_host_desktop_egress_rules` returns the copy's text.
- A writer edits the copy here and its copy of the permissions file, then
  pushes snapshots of both with
  `MachineCredentials.set_permissions_and_desktop_egress_rules`, which costs
  one remote command. An edit that is not pushed is discarded by the next
  refresh.

The rules file is the record of what the user chose. The rules in the
permissions file that make a desktop accept a routed request follow from it,
and are written in the same change as the route they serve (see below).

### The device-gated rule

The desktop gateway checks a routed request against the host's permissions
file (`hosts/<host_id>/latchkey_permissions.json` on this computer), like any
other request from that host. The rule that allows it is for one desktop: it
is gated on that desktop's device id by a `const`:

```json
{
  "rules": [{ "desktop-egress:<device id>:slack-api": ["any"] }],
  "schemas": {
    "desktop-egress:<device id>:slack-api": {
      "allOf": [
        { "$ref": "#/$defs/slack-api" },
        {
          "properties": {
            "customMetadata": {
              "type": "object",
              "properties": {
                "deviceId": { "const": "<device id>" },
                "account": { "type": "null" }
              },
              "required": ["deviceId"]
            }
          },
          "required": ["customMetadata"]
        }
      ]
    }
  }
}
```

The gate is on the device id because the permissions file is shared between
the user's computers: it is pushed to the machine, and every other computer
the user connects from adopts it. Without the gate, a rule for one desktop
would make every other computer forward the service's requests too.

A route needs one rule per scope of its service for each desktop it names
(`desktop_egress_forwarders`); a route of `["self"]` needs none. Whoever
writes a route writes these rules with it and deletes the ones no route needs
any more, so a desktop forwards exactly the services whose routes name it.
This is also why a route names its desktops one by one: there is no rule for
a desktop nobody named.

The device id reaches the check through detent's custom metadata. An embedder
starts the desktop gateway with `DETENT_CUSTOM_METADATA={"deviceId": "<id>"}`
in its environment (`imbue.mngr_latchkey.device_metadata.build_device_metadata_env`
builds the value; Imbue Studio passes it through the forward supervisor's
`extra_env`). Detent reads that variable as `customMetadata` whenever latchkey
supplies none of its own. Latchkey supplies `{"account": ...}` for every
request it injects credentials into, and supplies nothing for a routed
request, because it injects nothing into one. So `customMetadata.deviceId` is
visible only to checks on requests that carry their own credentials.

The `"account": { "type": "null" }` clause says the same thing in the rule
itself: latchkey reports the account whose credentials it injects, and it
injects none into a forwarded request, so the rule refuses any request that
carries one. One consequence is that a device-gated rule and a [per-account
grant](#per-account-grants) never match the same request: one requires
`customMetadata.account` and the other refuses it. Their order in the file
does not matter.

The permission is `any` because the desktop's check is only about whether this
computer sends the service's requests from its network. What the workspace may
do with the service was already decided on the machine, whose gateway ran the
per-account check before routing.

The desktop gateway runs with `LATCHKEY_PASSTHROUGH_UNKNOWN=1`. Latchkey
refuses a request that asks for no credential injection unless that is set.
The permission check still runs on such a request, and denies whatever no rule
allows.

`imbue.mngr_latchkey.desktop_egress` is the single owner of both shapes:

- `DesktopEgressRoute` is a route, and `build_desktop_egress_route` builds
  one from hops, refusing hops that do not form one with a
  `DesktopEgressError`. `desktop_egress_forwarders` gives the desktops a route
  names.
- `build_desktop_egress_grant` composes a rule (key, permissions, backing
  schema) for one desktop, and `list_desktop_egress_grants` reads rules back
  by inspecting the schema structure. As with per-account grants, the rule key
  (`desktop_egress_scope_key`) is only a name and is never parsed.
- `serialize_desktop_egress_rules` and `parse_desktop_egress_rules` write and
  read the rules file. Reading gives a `DesktopEgressRules`: the routes the
  file holds, and the services that a file written before routes turned on
  with a bare `true`, whose routes `desktop_egress_route_from_grants` derives
  from the rules in the permissions file.

## Remote gateway package

A remote host's VPS gets its gateway as one Debian package, `mngr-latchkey`,
built by `imbue.mngr_latchkey.remote.package` from the `remote/debian/tree/`
directory in this repository, which is laid out exactly as the package's files
land on the machine:

```
DEBIAN/control, postinst, prerm, postrm      the package, and what installing it does
usr/bin/mngr-latchkey                        the one command the desktop drives the machine through
usr/lib/mngr-latchkey/read-state             "mngr-latchkey read-state": assemble what the machine holds
usr/lib/mngr-latchkey/apply-state            "mngr-latchkey apply-state": make the machine match a document
usr/lib/mngr-latchkey/announce-device        "mngr-latchkey announce-device": record a desktop as connected
usr/lib/mngr-latchkey/list-requests          "mngr-latchkey list-requests": the permission requests the machine keeps
usr/lib/mngr-latchkey/forget-request         "mngr-latchkey forget-request": drop one, and withdraw it from every desktop
usr/lib/mngr-latchkey/gateway-run            what supervisord runs as latchkey-gateway
usr/lib/mngr-latchkey/tunnel-run             what supervisord runs as latchkey-tunnel (see below)
usr/lib/mngr-latchkey/functions              sourced by all of the above
usr/lib/mngr-latchkey/extensions/            the desktop-gateway proxy extension
etc/supervisor/conf.d/latchkey-*.conf        the two supervisord programs
etc/nftables.d/mngr-bridge-services.nft      the policy keeping the bridge-bound ports on the docker bridge
etc/systemd/system/mngr-bridge-services-firewall.service   the oneshot that loads it at boot
etc/systemd/system/supervisor.service.d/mngr-latchkey.conf starts supervisord after docker at boot
var/log/mngr-latchkey/                       gateway.log and tunnel.log
```

The machine keeps its own two secrets in its latchkey directory, on its disk
beside the credential store: `~/.latchkey/machine_encryption_key`, which that
store is encrypted with, and `~/.latchkey/machine_gateway_password`, which its
gateway holds every caller to. supervisord therefore brings the gateway back
after a reboot with none of the user's computers online (the drop-in above
makes it wait for the docker daemon, whose bridge address the gateway binds).
An agent that reaches the gateway over the reverse tunnel (see below) is the
exception: that tunnel is started only by a provisioning pass, so after a
reboot such an agent has no route to the gateway until the next one.
The directory is root's on the VPS and is not mounted into the agent's
container, so an agent cannot read it. Whoever can read the VPS's disk can
read the credentials on it: a snapshot or backup the provider takes, or the
image of a stopped machine, holds the key beside the store it opens. What
stays in RAM, under `/run/mngr-latchkey/`, is what should not outlive a boot:
the records of the connected desktops (see [Desktops](#desktops)) and the
scratch space a command's document is unpacked into. The gateway's wrapper
also leaves a copy of the two secrets there each time it starts
(`gateway_encryption_key` and `gateway_listen_password`), for a desktop on a
build that kept the machine's secrets in RAM and still reads them from there.

Files ending in `.j2` are jinja templates rendered from the versions, ports,
paths and names the Python side decides (`RemotePackageContext`), so there is
one source of truth for both. The build is pure Python (tar + ar), so it runs
on a macOS desktop, and it is reproducible: the package version is
`<plugin version>+<hash of the sources and context>`, so `dpkg -l mngr-latchkey`
on a VPS says exactly which build it runs.

Provisioning a host (`provision_remote_gateway`) is then five remote
operations, whatever state the machine is in: resolve the VPS's docker bridge
address (the one the gateway binds), upload
the `.deb`, run a short bootstrap (apt dependencies, Node.js from NodeSource,
`dpkg -i`), read the machine, apply what it should hold. When this computer
has no key recorded for the machine, the read also brings the machine's
credential store back, still encrypted, so that if the machine knows no key
either, the desktop's key can be tried against it here before the store is
given up on. The package's `postinst` installs the pinned latchkey CLI, the curl
shims from `imbue-ai/latchkey-curl-shims` (both version-gated, the shims
verified against sha256 sums pinned in the package) and the pinned [latchkey
plugins](#latchkey-plugins) (each gated on the commit stamped inside it), loads the nftables policy
(and enables the unit that re-loads it at boot) before the gateway
can start, scrubs what the ad-hoc provisioning left on a machine it
set up, and registers the supervisord programs. apt is never run from a maintainer
script (dpkg holds its lock), which is why the bootstrap exists.

An earlier build also installed an owner-exec daemon on the machine, which ran
commands for whoever held the owner's key and which nothing called. The
bootstrap removes it after the package's install, on every pass: it stops and
disables the `owner-exec-vm` unit and deletes the unit, the binary and its
version stamp under `/usr/local/bin`, and `/etc/owner-exec/`. The removal never
fails a pass. A desktop on a build from before this one puts the daemon back
on its own next pass, so the package's firewall policy drops the daemon's port
(8794) on every interface, which leaves a daemon that lingers reachable from
nowhere. The removal, that rule, and the firewall unit's ordering ahead of
`owner-exec-vm.service` are marked `CLEANUP:` in the code.

Every exchange with a provisioned machine afterwards is one of the five
commands, each a single remote command with a document on its stdin
(`<key> <base64>` lines in a quoted heredoc: data the shell never interprets,
and nothing from it reaches the `argv` of `mngr-latchkey`; of the `latchkey`
invocations its scripts make, only the service and account names travel in
`argv`, never a secret):

- `read-state` prints prefixed base64 answers: the secrets the gateway runs
  under, whether the machine has a credential store, its config, its policy,
  its desktop egress rules, the [format version](#data-format-changes) the
  policy is written in, a fingerprint of those three (one SHA-256 over the
  files as they are on disk), whether it holds a reverse tunnel's keypair, when
  the document carries `container_host_id` the `--add-host` mappings that
  host's container was created with, when the machine runs a doorway the
  [owner operations](#operations-a-machine-names) it serves, and, when it carries
  `include_credential_store`, its credential store as it holds it, still
  encrypted under its own key. Nothing on the machine decrypts the store: the
  asking computer re-encrypts it for itself, so no key of that computer's
  reaches the machine.
- `apply-state` applies whichever entries the document carries, in a fixed
  order under one `set -e`, and answers with the fingerprint of the policy
  the machine holds afterwards. A document carrying
  `expected_policy_fingerprint` is applied only while the machine's own
  fingerprint is still that one; otherwise nothing is applied and the last
  line says the policy changed. The entries: the machine's own key and listen
  password
  (adopted, refused if the machine already runs under different ones), the
  config, a credential bundle to merge or an account to clear, the desktop
  egress rules, the policy, the format version the policy and the rules are
  written in, the address the gateway binds (`gateway.conf`
  under `~/.latchkey`), the container to tunnel into, and a gateway restart.
  Whatever the document carries, it also refreshes the gateway's extension
  from the package's copy, so a restart loads the installed package's version.
- `announce-device` records the desktop that sent it as connected to the
  machine (see [Desktops](#desktops)): its record, named by its device id,
  lands under the RAM-backed `devices/` directory.
- `list-requests` answers with the permission requests the machine keeps for
  the user's desktops (see [Permission requests across desktops](#permission-requests-across-desktops)),
  as one JSON array; `forget-request` drops the one the document names
  (`request_id`) and withdraws it from every connected desktop, through the
  machine's own gateway, best-effort.

The gateway binds the VPS's docker bridge address, which the agent's container
reaches as `http://host.docker.internal:1989` through the `--add-host` mapping
the VPS provider creates every container with. The `latchkey-tunnel` program
is not autostarted: provisioning hands `apply-state` a container to tunnel
into only for an agent whose `LATCHKEY_GATEWAY` names its own loopback -- a
container created without the mapping (the read reports none among its
creation-time extra hosts), or one an earlier provisioning already tunneled
into (the read reports the keypair that tunnel authenticates with) -- and the
tunnel then forwards the container's loopback port to the address the gateway
binds. That whole route is marked `CLEANUP:` in the code for removal once no
such container remains; each kept tunnel is logged at `INFO` so it is known
when that is.

`imbue.mngr_latchkey.remote._machine` owns the Python side of that protocol;
the credential transfers in `remote._transfer` and provisioning are both
clients of it. To look at a machine by hand:

```sh
dpkg -l mngr-latchkey
cat /etc/mngr-machine/generation
mngr-latchkey read-state </dev/null
ls -l /run/mngr-latchkey/devices/
supervisorctl status latchkey-gateway latchkey-tunnel
tail /var/log/mngr-latchkey/gateway.log
```

### Machine generations

A machine runs one of two generations of software, and a build drives both. A
**generation** is a whole number recorded in `/etc/mngr-machine/generation`
(root's, readable by all). It says which software the machine runs, or is to
run:

- **Generation 1** is the `mngr-latchkey` package described above: a gateway
  under supervisord, driven by five shell commands. A machine without the file
  is generation 1 too.
- **Generation 2** is the [doorway](../doorway/README.md), the `imbue-doorway`
  package: one process that serves the machine's agents and answers the same
  five documents itself, on a socket only root can open
  (`/run/imbue-doorway/owner.sock`). It is a project of its own, which this
  plugin neither builds nor looks inside.

A generation changes only when a machine's software stops serving what a build
of the generation before sends it, or can no longer be replaced by that build's
package; a new build of a package is not a new generation. The path names no
package, because every generation writes it, and no package removes the file,
on removal or on purge.

Each package's `postinst` writes its own generation there as its last step. A
machine can also be marked ahead of an install
(`machine_generation_write_command`), and that is what decides which software
it gets: **a provisioning pass installs the package of the generation it
finds.** The pass's first command reads it.

- For generation 1 the pass builds and installs the `mngr-latchkey` package,
  as described above. A pass that holds the doorway's installer (see
  [How generation 2 is installed](#how-generation-2-is-installed)) then moves
  the machine to the doorway, once the generation 1 read has looked at its
  container: it marks the machine generation 2 and goes on as a pass that
  found it so. A machine whose container reaches the gateway over the
  reverse tunnel is not moved, since the doorway has none; such a pass goes
  on as a generation 1 pass and answers that the machine keeps its gateway
  (`MachinePassOutcome.GATEWAY_FOR_TUNNEL`), which discovery records in a
  `machine_keeps_gateway` marker in the host's directory here
  (`record_machine_as_keeping_gateway`, read by the desktop app through
  `is_machine_recorded_as_keeping_gateway` to say the host needs
  recreating) and says once per host at `INFO`. A pass that finds the machine
  running the doorway removes the marker. A pass with no installer moves
  nothing and says nothing of it; one whose directory cannot be read, or holds
  packages for other architectures than the machine's alone, warns and moves
  nothing, so such a directory costs the machine its move and not its pass.
  Once the pass's record of the marker stands, discovery records the pass as
  finished in a `machine_pass_finished` marker beside it
  (`record_machine_pass_as_finished`, read through
  `is_machine_pass_recorded_as_finished`): before the first one, a machine
  that keeps its gateway is not yet recorded as one, so the desktop app holds
  the workspace's automatic updates until it is there. A pass that could not
  write or remove `machine_keeps_gateway` records no finished pass.
- For generation 2 it runs the doorway's own installer, read from the
  directory the forward was given (`--doorway-package-directory`, see
  [How generation 2 is installed](#how-generation-2-is-installed)). Installing
  the doorway removes the `mngr-latchkey` package, which the doorway's
  conflicts with. The installer
  installs nothing on a machine whose policy is in a format its build's
  doorway does not know, and the pass leaves such a machine alone as it
  leaves one of a newer generation (`MachineNewerError`). The pass then
  reads the machine and applies what it should hold with the same documents,
  except that it looks at no container and wires no reverse tunnel: the
  doorway has none. It sends no policy and no config to a doorway that keeps
  them itself, which every doorway of this build does (see
  [A machine that keeps a policy of its own](#a-machine-that-keeps-a-policy-of-its-own)
  and the [doorway's README](../doorway/README.md)). A forward that was given no directory leaves such a
  machine alone, as it leaves a machine of a newer generation.

Every exchange with a machine is one remote command that reads the generation
where it runs and hands the document to whichever software is there
(`_remote_command`): `curl` against the doorway's socket for generation 2, the
`mngr-latchkey` command for generation 1. So this computer keeps no record of
a machine's generation, and a machine that is moved between the two is
followed by the next command. A doorway answers with the same lines the
scripts print, and reports a document it could not apply in the answer itself
(`MNGR_LATCHKEY_OUTCOME=FAILED`, after a line that says why), which raises the
same `MachineTransferError` a failed script does. Its answer to `read-state`
carries one line the scripts' does not: the
[owner operations](#operations-a-machine-names) it serves.

`mngr latchkey set-machine-generation --host-id <host> --agent-id <agent>
--generation <1|2>` moves one machine by hand: it marks the machine and runs a
pass, which installs the doorway as every pass does (it takes
`--doorway-package-directory`, `--doorway-repository` and `--doorway-channel`
as the forward does). The move keeps the machine's key, its gateway's password and its
credential store. A doorway rewrites the machine's policy as it starts, in
format 2: the grants for the user's computers leave it for
`device_grants_before_split.json`. A machine
whose container reaches the gateway over the reverse tunnel is not moved to
the doorway, and a machine whose doorway has rewritten its policy in format 2
is not moved
back: the package's side does not read that policy. A running forward that drives the machine follows it with its
next command; one that left the machine alone for want of the doorway's
package looks at it again when it is restarted or the host stops and starts.
A machine moved back is moved to the doorway again by the next pass of any
forward that holds the doorway's installer, which every packaged app's does.
Imbue Studio marks a new workspace's machine for the doorway by
having `mngr create` run the marking command on the outer machine
(`--post-host-create-outer-command`), so the first pass installs the doorway
and the `mngr-latchkey` package is never installed there.

Whatever creates a machine before any of the user's computers reaches it can
leave it running the doorway itself, with
`install_doorway_on_new_machine(host, host_id, artifact_dir, package, source, version)` in
`remote/provisioning.py`. It marks the machine as generation 2, uploads and
installs the doorway's package (the step a pass runs; `version`, a
`DoorwayVersion` or `None`, names the release the machine is to install from
the repository when the directory holds no package, which a pass never does),
and sends the machine its docker bridge address as the address to bind. It sends no key and no
gateway password: the doorway makes its key when
it first starts, and serves its owner socket and no agent until the machine
is handed a password. A machine of a newer generation is left as it is
(`MachineNewerError`). The first provisioning pass that reaches the machine
later finds generation 2 and goes on from there.

A build leaves a machine of a newer generation than it drives alone. Every
command it sends a machine starts with a few lines of shell that read the file
(`machine_generation_check`): the provisioning pass's first command, the
`mngr-latchkey` package's bootstrap script, and each of the five commands. The
doorway's installer reads the file itself, and stops the same way. On a newer machine the command
runs nothing else, exits successfully and ends with
`MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER`, and the caller raises
`MachineNewerError`. A file that does not hold a whole number reads as
generation 1, so the next pass installs the package and rewrites it. A build
from before the doorway drives generation 1 alone, and leaves a machine that
runs the doorway alone in the same way.

Discovery handles that error apart from every failure of a wiring step,
whether a provisioning pass or an announcement meets it (another of the user's
computers can upgrade a machine while this one runs). It logs once, at `INFO`,
that the machine is left alone until this computer is updated; it records the
machine as newer in a `machine_newer` marker in the host's directory here, which
the desktop app reads; and it sends the machine nothing more, not even this
computer's announcement, until the host stops and starts, moves to another
machine, or `mngr latchkey forward` restarts. A pass that then provisions the
machine removes the marker. Because this computer is not announced, the machine
routes nothing to it: permission requests go to the user's other computers.

A host recorded that way has a machine of its own (`has_machine_of_its_own`),
whether or not this computer ever provisioned it, so nothing about it is
answered from this computer's own store. `mngr latchkey register-agent` for
such a host registers the agent in the copy here and exits with an error that
names the remedy: update mngr, or the app that runs it, on this computer.

#### How generation 2 is installed

The doorway is a Debian package, `imbue-doorway`, that carries everything it
runs. Imbue publishes it in two apt repositories it signs: `release`, at
`https://apt.imbuepackages.com/doorway/release/`, which the machines of staging
and production follow, and `dev`, at an address of its own in the dev tier's
Cloudflare account, which those of development and CI tiers follow. A machine
that runs the doorway updates it from the one it follows when its workspace's
update asks (see the [doorway's README](../doorway/README.md)). This plugin's
part is the first install.

What installs the doorway is a directory the doorway's own build writes
(`libs/doorway/dist-package`, which a packaged app ships as
`resources/doorway/machine-package/`), which `load_doorway_machine_package`
reads:

- `manifest.json` names the installer, says which generation it installs, and
  lists the packages built beside it, by Debian architecture:
  `{"installer_filename": "install.sh", "machine_generation": 2,
  "local_packages": {"amd64": {"filename": "imbue-doorway_<version>_amd64.deb",
  "version": "<version>"}}}`. What a packaged app ships lists none. A manifest
  that names a path, a file that is not there, or another generation is
  refused (`DoorwayPackageError`), and so fails the pass of a machine that runs
  the doorway, and of no other machine.
- `install.sh` is the installer: a POSIX `sh` script sent as the text of one
  remote command, after five lines that set the shell variables it reads
  (`doorway_install_command`).
  An install that was to come from the repository and could not read it ends
  with `MNGR_LATCHKEY_OUTCOME=REPOSITORY_NOT_READ`, and the pass raises
  `DoorwayRepositoryNotReadError`: a repository that is yet to be published,
  or its outage, which the forward's next discovery cycle tries again as it
  does a machine it could not reach. One that was asked for a version the
  suite it read does not list ends with
  `MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED`, and the caller raises
  `DoorwayVersionNotListedError`: nothing but a release and a promotion of
  the doorway fixes that, and a bake checks the suite before it asks.
  An install that went on without the repository, on a machine the installer
  could give no apt entry because the repository holds no index apt accepts,
  prints `MNGR_LATCHKEY_NOTE=REPOSITORY_NOT_FOLLOWED`, and the pass logs a
  warning: that machine can update its doorway from nowhere until a later
  install finds the repository there.
- A `.deb` for each architecture the manifest lists.

| Variable | What the pass sets it to |
|---|---|
| `_dw_repository` | The repository the machine is to follow: `release` or `dev` (`--doorway-repository`) |
| `_dw_channel` | The suite of it the machine is to follow: `stable`, `beta` or `alpha` (`--doorway-channel`) |
| `_dw_local_package` | Where on the machine a package was uploaded to, or empty |
| `_dw_local_package_version` | The version of that package, or empty, by which the installer tells, when the command is sent again after a lost connection and the upload is gone, an install it already made from one that failed |
| `_dw_version` | The release, `X.Y.Z`, the machine is to install from the repository, or empty for the newest the suite lists; a pass always leaves it empty, and a bake on a tier that follows the `release` repository sets it to the release its template names |

The installer holds each repository's address and public key, so whoever sends
it names a repository and holds no key. It writes the machine's keyring and
its apt sources entry, each only where the machine holds none, keeps an entry
it wrote only where apt can read the repository through it, and then
installs. What it installs depends on the repository the machine follows, on
what the directory holds, and on the machine's architecture, which the pass's
first command reads with `dpkg --print-architecture`, beside the docker bridge
address and the generation.

A package the directory holds is a development build of a checkout's doorway,
and reaches a machine only where the machine follows the `dev` repository
(`doorway_package_for_source`). A machine that follows the `release`
repository runs a released doorway and nothing else: the forward and `mngr
latchkey set-machine-generation` give it the installer alone, as though the
directory held no package, and say so in one warning that names the packages
left alone (once for as long as a forward runs, and nothing per machine).

| What the machine is given | What the pass does |
|---|---|
| A package for its architecture (`dev` alone) | Uploads it and runs the installer with it, on every pass, whatever version the machine runs |
| No package: the directory holds none, or the machine follows `release` | Runs the installer with none: it installs the version `_dw_version` names, else the newest the channel's suite lists, from the repository on a machine that holds no doorway able to update itself, and nothing on one that does |
| Packages for other architectures alone (`dev` alone) | Fails the pass of a machine that runs the doorway (`RemoteGatewayError`), and says which architecture no package was built for; a generation 1 machine is left on its gateway with a warning, and not moved |

So an app that ships no package installs the doorway on a machine once, and
afterwards leaves the machine's version to its workspace's update. A checkout in which
`just doorway-package` built a package keeps getting that build onto a machine
that follows the `dev` repository with each pass. It is not replaced by the
repository's version in the third case, because a build that holds a package
for such a machine is one whose package is meant to reach it.

Whatever creates a machine installs the same way before any desktop reaches it
(`install_doorway_on_new_machine`, which `minds-admin pool create` runs on each
slice it bakes, naming the release the template's `system/config/doorway.toml`
names where the tier follows the `release` repository), and so does `mngr
latchkey set-machine-generation`. `doorway_source.py` holds the reader of that
file (`read_template_doorway_version_file`, and `parse_template_doorway_version`
for its text): a file that is absent, or whose `version` is commented out,
names none, and a value that is not a release (`DoorwayVersion`, `X.Y.Z`) is
refused with the file named (`TemplateDoorwayConfigError`).

## Machine stores

Credentials belong to the machine that uses them: the user's computer owns one
credential store (shared by every local host), and each remote host's VPS owns
its own. So that a remote host's credentials can be *read* with the ordinary
offline latchkey commands -- and so a browser sign-in has somewhere to land
before it is handed over -- every remote host gets a **machine store**: its
existing per-host directory, made into a usable `LATCHKEY_DIRECTORY`. It is a
scratch pad, refilled from the machine (`MachineCredentials.refresh`) whenever
what it says is about to be shown or acted on, never trusted between times:

```
<latchkey_directory>/mngr_latchkey/hosts/<host_id>/
    credentials.json.enc          this machine's credentials      (owned)
    data-format-version           the mirror's own format stamp   (owned)
    latchkey_permissions.json     the machine's policy, cached    (owned)
    proxyRules.json               its desktop egress rules, cached (owned)
    permissions-format-version    the format the policy is in, cached (owned)
    machine_encryption_key        the machine's own key           (owned)
    machine_newer                 present when the machine runs software of a
                                  newer generation than this build's (owned)
    config.json                   the desktop's settings, with the machine's
                                  own custom services             (owned)
    plugins/                   -> the desktop's latchkey plugins
    permissions.json           -> latchkey_permissions.json
    browser_state.json.enc     -> the desktop's browser state
    encryption_key             -> the desktop's encryption key
    last-daily-count           -> the desktop's usage-ping stamp
```

The last of those is shared for a plainer reason than the rest: it rate-limits
latchkey's once-a-day usage ping, which is about the user, so an unshared stamp
would make an ordinary offline read against each machine store ping once a day
per remote host.

The config is the one file that is neither shared nor simply owned. Upstream
reads it for the browser this computer signs in with and for the services the
store can name, so it is rebuilt from the desktop's file -- with this
computer's own custom services left out and the machine's put in their place
(`core.build_config_with_custom_services`, applied by
`_mirror.write_machine_store_config`) -- every time the store is materialized.
The custom services a machine can name are its own: an approval registers one
in the machine store's config and the connect that follows carries it to the
machine, a sign-out of its last account deregisters it in both places, and
`refresh` adopts the set the machine's config registers, so a second computer
sees the connections the first one created there and a service either one
deregistered is gone from both. A build that shared the desktop's config into
every store by link is migrated the first time such a store is materialized:
the link is replaced by a file holding what it resolved to.

`imbue.mngr_latchkey.remote._mirror` owns that layout. Two properties are worth
knowing:

- **A mirror is held under the desktop's key**, whatever key the mirrored
  machine uses for its own store. Upstream encrypts the browser session with
  the same per-directory key as the credential store, so this is what lets every
  machine store share one browser session (which keeps signing a second machine
  in to a service down to a consent click rather than a full re-login).
  Transfers re-encrypt at the boundary instead, and always on this computer,
  with the copy of the machine's key it records: what is shipped to a machine
  is encrypted with *its* key (`Latchkey.export_credentials_subset`'s
  `destination_key`, handed to the CLI on stdin so it never reaches `argv`),
  and a store read back arrives under the machine's key and is re-encrypted
  for the desktop here (`Latchkey.reencrypt_foreign_store`). The desktop's own
  key never leaves this computer.

- **Each machine's key is recorded in its machine store -- as a mirror, not the
  truth.** A machine keeps its own key in its latchkey directory
  (`~/.latchkey/machine_encryption_key`, see [Remote gateway
  package](#remote-gateway-package)), and that copy is authoritative: any of
  the user's computers may have provisioned the machine, so each desktop's
  provisioning pass *adopts* the key the machine holds rather than deciding
  one. The record here is what a push to the machine is encrypted with, so a
  push needs no read first, and what says a provisioning pass from this
  computer has reached the machine. It is also what a machine that lost its
  key is handed back on the next provisioning pass, so its store stays
  readable. Only a machine that holds no key, with none recorded here, gets
  one decided: a fresh key when it holds no credential store, and otherwise --
  a store whose key nobody present holds -- the store is abandoned and a fresh
  key minted, because signing in again is always possible and a store without
  its key can never be read again. One case is handled before a store is
  abandoned, for machines set up by a build older than minds-v0.5.1, which
  gave every machine the desktop's key: the desktop's key is tried against the
  copy of the store the read brought back, so it reaches the machine only once
  it is known to be the machine's own.

- **A machine's gateway listen password is the machine's too, and is adopted
  for a blunter reason.** It is the password the workspaces on that
  machine present (`LATCHKEY_GATEWAY_PASSWORD`), and their host env file is
  written once, at `mngr create`, with nothing to rewrite it afterwards. So the
  value the creating computer chose is fixed for the machine's whole life: a
  second computer that wrote its own here would answer every request those
  workspaces make with a 401. Provisioning therefore leaves the password the
  machine holds (`~/.latchkey/machine_gateway_password`) as it is, and only
  seeds its own value (`Latchkey.derive_gateway_password`,
  which is also what it bakes into the workspaces it creates) into a machine
  that holds none. A machine set up by a build that kept the password in RAM,
  and that lost it to a reboot, is handed back the copy that build recorded in
  the machine store (`machine_gateway_password`) instead. The password the *desktop* gateway listens on is a
  separate secret, and the one place the two used to be the same is described
  under [Remote desktop-gateway proxy
  extension](#remote-desktop-gateway-proxy-extension).

- **A machine store is not a plugin root.** `Latchkey.plugin_data_dir` would
  resolve to a nested `mngr_latchkey/` underneath it, and `initialize()` would
  merge this package's half of the config into the store's copy as though it
  were the desktop's, so only the credential/service-introspection subset of
  `Latchkey` may be pointed at one.

`imbue.mngr_latchkey.remote.credentials` is how a machine is reached.
`MachineCredentials` is built for the duration of one exchange -- the caller
opens the machine's outer host, does what it came to do, and lets both go --
and every method costs a single remote command, except the two that change a
machine's custom-service set, which read the machine's config first:
`connect_service` (for a custom service, with the machine's config installed
again with its registration added, read from the machine store),
`disconnect_account` (for a custom service's last account, with the config
installed again without it), `set_permissions`,
`connect_service_with_permissions` and
`set_permissions_and_desktop_egress_rules` push,
`register_service` and `deregister_service` install the config alone (the
registration or deregistration of a custom service, with no credential and no
policy in the same command), and
`refresh` reads the machine's credentials, its policy, its [desktop egress
rules](#the-rules-file) *and* its custom services back in one go. Nothing is
queued: an exchange either succeeds before its caller returns or raises
`RemoteGatewayError`, so an embedder (the Imbue Studio desktop app) can block a
user's click on it and report what the machine said.

Those scripts never reach the logs. Each one embeds what it is moving -- a
credential store, the machine's own key, or the policy being applied -- so its text is as sensitive as what it carries, and at a whole
base64-encoded store on one line it is far too big to read anyway. Each is run
inside `commands_kept_out_of_logs` (`imbue.mngr.utils.command_logging`), so the
host layer traces a stand-in naming the kind of script and its size in place of
the command, and pyinfra's own echo of the command it is about to run is
dropped along with it.

`refresh` also settles which side wins, and for both halves the answer is the
machine. The credentials are obviously its own -- only it can rotate the tokens
it holds. The policy is its own for a less obvious reason: the user may have
more than one computer, and any of them can push a grant. A desktop that
treated its own copy as the truth would quietly revert what another computer
granted, so what the machine holds is adopted here instead. The one write
`refresh` makes toward the machine is the seed: a machine with no policy at all
gets this desktop's copy, which is how a freshly provisioned gateway stops
permitting everything.

What keeps that safe is that the copy here is never edited *without* being
pushed, and never pushed on trust that it is still the machine's. A writer of
`latchkey_permissions.json` -- a grant, an agent registration, a recovery
repair -- reads the machine's policy back (adopting it over the copy
here) at the start of the same operation, makes its edit on that fresh copy,
and pushes the result to the machine in the same breath. A push that fails is
reported (to the user when there is one to report to, to the log otherwise)
rather than left behind as a local edit that a later refresh would silently
discard; a read that fails stops the push, since a snapshot of a copy that may
lag the machine would replace whatever the machine gained since -- a grant
made from another of the user's computers, say -- with this computer's stale
idea of it.

Every push of the policy is conditional, so nothing is ever pushed on trust.
The machine's `read-state` and `apply-state` both answer with its fingerprint
of the policy it holds, computed on the machine. A read and every push leave it
in `<latchkey_directory>/mngr_latchkey/hosts/<host_id>/machine-policy-record.json`,
beside the copies it is about, and `set_permissions`,
`set_permissions_and_desktop_egress_rules` and
`connect_service_with_permissions` hand it back: the machine's `apply-state`
compares it with what it holds and, when they differ, installs nothing and the
push raises `MachinePolicyChangedError`. So does a push with nothing on record
to hand back, which is not sent at all. The writer then reads the machine and
makes its edit again. Callers never see a fingerprint.

What stays the writer's is knowing that the copy it edits is the one the
record is about. Reading first always makes it so. A writer that would rather
skip the read asks `can_edit_host_policy_without_reading`, which is true while
the copies are still as they stood when the machine gave the fingerprint on
record, and reads when it is false -- after a push that failed and left its
edit behind, say. The Imbue Studio desktop app carries a Permissions tab toggle
this way, so the click costs one round trip instead of two.

A machine whose package answers with no fingerprint checks none either. A read
of one leaves a record that covers exactly one push, so its writers keep
reading before every write, as they always did.

The one write `refresh` makes after adopting is the migration: a machine whose
policy is in a format older than this build writes has it brought up to date here
and handed back in a second command (see [Data-format
changes](#data-format-changes)). `refresh(None)`, called without a migration
context, migrates nothing and pushes nothing migrated. A machine's policy in
an older format is adopted as it is, so the copy here stays in that older
format. One stamped newer than this build reads is not adopted: the copy here
and its stamp stay as they were, and the machine's policy is kept beside the
copy. Either way the `FetchedMachineState` it returns says which format the
machine's policy is in. It is the read for a caller that reports the format
instead of changing it.

### Operations a machine names

A machine's doorway serves *owner operations*: requests to its owner socket
that each make one change (`credentials.add`, `services.register`,
`devices.announce`, and so on; the doorway's `OPERATION_NAMES` lists them). A
doorway that serves any names them in its answer to `read-state`, in one more
line: `MNGR_LATCHKEY_OPERATIONS=<base64 of a JSON list of the names>`. The
`mngr-latchkey` package prints no such line, and a machine that prints none
names no operation.

Three reads of a machine's state record what it named, none included, in
`<latchkey_directory>/mngr_latchkey/hosts/<host_id>/machine-operations-record.json`:
`MachineCredentials.refresh`, the read of the config a custom-service push
begins with, and a provisioning pass's read. The record is a file of its own,
so it outlives the policy record beside it, which a refused push drops.
`operations_named_by_machine(data_dir, host_id)` reads it: empty for a machine
that named none or was never read, and a `LatchkeyStoreError` for a record
that cannot be read.

A change that an operation makes is the doorway's to make. An embedder sends
such a machine the operation, and the methods of `MachineCredentials` that
would push the same change raise `MachineOperationOwnedError`, naming the
operation, before anything is sent:

| A push of | by | is refused when the machine names |
|---|---|---|
| a credential | `connect_service`, `connect_service_with_permissions` | `credentials.add` |
| a clearing | `disconnect_account` | `credentials.clear` |
| a config that registers a custom service | the two connects, for a custom service, and `register_service` | `services.register` |
| a config that deregisters one | `disconnect_account` with `is_service_deregistered`, and `deregister_service` | `services.remove` |

One operation has no push for a twin: `machine.web-access`, which opens and
closes the doorway's signed listener with its workspace's web access.
`set_web_access_by_operation(host, host_id, is_open)` in
`remote/doorway_owner.py` sends it (`POST doorway/v1/machine/web-access`, with
`{"is_open", "host_id"}` as its body) and answers what the doorway then says
of the listener. It raises `DoorwayOperationNotServedError` for a doorway that
serves nothing at the path and `MachineHasNoDoorwayError` for a machine that
runs none, so an embedder asks the record first and sends the operation only
to a machine that named it.

A push that begins with a read of the machine's config checks again after it,
so a machine moved to a doorway since this computer last read it is found by
that read. For a machine that does not name `policy.route` nothing else is
refused. `set_permissions` and `set_permissions_and_desktop_egress_rules`, the
seed and the migration that `refresh` makes, and everything a provisioning
pass installs (the machine's key and listen password, the address its gateway
binds, the bundled config, the tunnel) travel as described above: a push of
the policy is conditional on the fingerprint, which an operation changes.

#### A machine that keeps a policy of its own

A machine that names `policy.route` keeps its policy, its routes and its
permission requests itself, and takes none of them from a computer.
`is_host_policy_this_computers_own(data_dir, host_id)` says so: from the
record of what the machine named, and for good once this computer has taken
the host's policy over (below), whatever the machine names afterwards. For
such a machine:

- `hosts/<host_id>/latchkey_permissions.json` here is this computer's own
  policy for the host: what its gateway checks a request the machine forwards
  against. It is never read from the machine and never sent to it.
- `MachineCredentials.refresh` adopts the machine's credentials and custom
  services, and neither its policy, its rules file nor its format stamp. It
  seeds nothing, migrates nothing and records no fingerprint.
- The machine's doorway answers the stamp and the fingerprint of its policy
  in `read-state`, and not the policy. So `permissions_json` is `None` in
  what a read of such a machine returns, though the machine holds a policy.
- `set_permissions`, `set_permissions_and_desktop_egress_rules`, the seed and
  `migrate_permissions_and_push` raise `MachineOperationOwnedError`, naming
  `policy.route`. `connect_service_with_permissions` is refused before its
  policy is looked at, for the credential it carries: it raises it naming
  `credentials.add`, which a doorway that names `policy.route` names too.
- A provisioning pass sends the address the gateway binds and the restart, and
  the listen password and the key only to a machine that holds none. It sends
  no policy and no config, adopts no policy, and migrates nothing.
- `mngr latchkey register-agent` and `set_registered_agents_for_host` write
  the file here and push nothing.
- The file's baseline is `COMPUTER_BASELINE_PERMISSIONS`: the agent baseline
  and one more permission, which allows `POST /permission-requests/changed`,
  the route such a machine calls on each connected computer when its requests
  change.

The file here was a copy of the machine's whole policy until the machine
stopped taking one. `imbue.mngr_latchkey.computer_policy` makes it the
computer's own, once for each host:
`take_over_computer_policy(data_dir, host_id, device_id, grants_before_split,
embedder_api_permission_prefixes)`
rewrites it as the baseline, the host's registered agents as the file listed
them, and the computer's own grants, taken from the file and from the fragment
the machine's snapshot answers as `grants_before_split`. A computer's own
grants are the permissions that name its device id (a shared path, commands),
the ones whose names start with a prefix the embedder passes for its own API
(`embedder_api_permission_prefixes`),
and the `desktop-egress:<device id>:<scope>` rules. Everything else the copy
held is dropped. `hosts/<host_id>/computer-policy-record` records that it was
done, so a grant turned off afterwards is not brought back, and so that the
file stays this computer's own: a machine that named `policy.route` and no
longer does has no policy adopted over it. For a host whose machine does not
name `policy.route`, `take_over_computer_policy` raises
`HostPolicyNotComputersOwnError` and writes nothing: that host's file is the
only copy of its policy, or a copy of the one its machine takes whole.

The takeover, the writers of a host's registered agents
(`register_agent_for_host`, `set_registered_agents_for_host`) and a migration
each hold `host_policy_lock(data_dir, host_id)` from their read of the file to
their write. The lock excludes other threads and other processes, so no two of
them start from the same read, and none holds it across an exchange with a
machine. The gateway's own writes of the file are another process's and do
not take it.

A browser sign-in still runs on the computer the user sits at, and a machine
that names `credentials.add` takes its result as a bundle: a credential store
that holds the one account, encrypted under a key made for that delivery.
`imbue.mngr_latchkey.remote.sign_in_store` is what an embedder builds one
with. `materialize_sign_in_store` makes a latchkey directory for the one
sign-in under `<latchkey_directory>/mngr_latchkey/sign_ins/`, which shares
this computer's browser session, key and plugins by link and names the
registered services it is given, so nothing of the machine's own store, and
not the machine's key, is read. `export_account_bundle` answers the signed-in
account encrypted under a key from `generate_delivery_key`, and
`remove_sign_in_store` removes the directory with the credential it holds.

The registered services such a directory names come from the machine's
catalog, and `imbue.mngr_latchkey.catalog_registrations` is what turns one
into an entry of latchkey's `config.json`.
`registered_service_entry_from_catalog_registration` holds a machine's
description of a service to what a registration could be: the name its origin
gives, a sign-in that stays with that origin's domain, and a header that
carries a credential nowhere else. `hold_mcp_sign_in_to_what_its_server_publishes`
then holds the one sign-in that is about to run, when it is an MCP server's,
to the OAuth endpoints the server publishes. Both raise `CustomServiceError`,
and anything that runs a browser sign-in against a machine's word uses them:
the desktop's backend, and the sandbox a sign-in from the web runs in.

A `Latchkey` built with a `shutdown_event` ends the `latchkey auth` commands
it runs when the event is set, which is how an embedder ends a sign-in its
user abandoned.

## Latchkey plugins

Latchkey only builds in services that talk to a documented, public API. A
service that rides an undocumented one ships as a
[plugin](https://github.com/imbue-ai/latchkey/blob/main/docs/plugins.md): an ES
module package in `<LATCHKEY_DIRECTORY>/plugins/<name>`, which latchkey loads
as it starts and from then on treats like a built-in service. A plugin runs
inside latchkey with access to every stored credential, so the only plugins
ever installed are the ones this build pins, each at one commit of its
repository: `KNOWN_SERVICE_PLUGINS` in `imbue.mngr_latchkey.service_plugins`
(Garmin Connect, Spotify and Strava). Imbue Studio shows their services as
experimental connectors. Three properties are worth knowing:

- **Every machine has the same plugins.** `mngr latchkey forward` installs
  them into its latchkey directory before it starts the gateway
  (`install_known_service_plugins`), and a remote host's `mngr-latchkey`
  package installs them into the machine's `~/.latchkey/plugins` from its
  `postinst`, rendered from the same pins. Each install is the tarball GitHub
  serves for the pinned commit, unpacked beside its destination under a name
  latchkey skips and renamed into place, with the commit written to
  `.mngr-latchkey-commit` inside the plugin. A plugin whose stamp names the
  pinned commit costs nothing on the next start, so nothing is downloaded in
  the steady state; a symlink in a plugin's place is left alone, as a checkout
  somebody put there; anything else under the name is replaced. Machine
  stores share this computer's
  `plugins` directory by symlink (see [Machine stores](#machine-stores)), and
  the scratch directory a foreign store is re-encrypted in links it as well,
  because latchkey reads a credential whose type a plugin defines only with
  that plugin loaded.

- **A plugin is optional, and never holds a gateway up for long.** Latchkey
  serves every other service without it, so on both sides the plugins are
  downloaded concurrently, each download is bounded, and a plugin that cannot
  be downloaded or unpacked (GitHub unreachable, its repository gone) is
  skipped with a warning, leaving whatever copy is installed in place. Here
  the installs run on a thread each and the gateway starts once the slowest
  is over, without the services of a skipped plugin until the next start
  installs it. On a remote host the `postinst` starts the downloads in the
  background before anything else it installs and waits for them only where
  it is about to start the gateway, so they overlap the rest of the install;
  a skipped plugin does not fail the install, is reported on the `postinst`'s
  stderr, which provisioning logs here as a warning, and is tried again by the
  host's next provisioning pass.

- **A gateway loads plugins only as it starts.** The install runs before the
  gateway is spawned, here and on the machine alike (the `postinst` restarts
  the machine's gateway when it changed a plugin), so a running gateway never
  needs to be told.

**To move a pin**, set the plugin's `commit` in `KNOWN_SERVICE_PLUGINS` to the
new commit of its `main` (`git ls-remote https://github.com/<repository>
HEAD`) and check that the plugin's `latchkeyVersion` range admits the latchkey
this build pins (`LATCHKEY_MIN_VERSION` and `remote/package.py`'s
`LATCHKEY_VERSION`): latchkey refuses to start with a plugin it cannot load,
which would take every gateway down. Every computer installs the new commit on
its next start, and every remote host on its next provisioning pass (the
package version changes with the pins). A computer does so only while the
latchkey it runs still loads the commit it already holds: `latchkey --version`
runs before the install (`Latchkey.initialize`) and loads every plugin, so a
latchkey release that refuses an installed commit stops there, and moving the
pin does not reach that computer.

A plugin's service has no Detent schemas, so the catalog gives each one a
single scope pinned to the hosts its API lives on, with the catch-all as its
only permission -- the shape a custom service gets (`custom_services.py`).
Every catalog with a `latchkey_directory` names them (`ServicesCatalog`, and
the `services.json` materialized for the gateway).

`latchkey auth re-encrypt`, which every credential transfer between this
computer and a machine goes through, carries the credential types a plugin
defines only from latchkey 3.22.1, which `LATCHKEY_MIN_VERSION` is above.

## Permissions config

The package owns the `latchkey_permissions.json` schema (a subset of
detent's rule format). Per-host edits go through the gateway's
bundled `permissions` extension (see [Gateway HTTP extensions](#gateway-http-extensions));
only the deny-all default, the admin file, and the per-agent opaque
baseline are written directly via `imbue.mngr_latchkey.store.save_permissions`.

### Per-account grants

Third-party service access is granted **per latchkey account**, not per
service. Latchkey (>= 3.2.0) tells detent which account's credentials it
injected into a request (as `customMetadata.account`; the unnamed default
account is the empty string), and detent (>= 1.11.0) can compose schemas, so
each grant is a rule keyed `<scope>:<account>` backed by a generated schema
that intersects the built-in scope with that account:

```json
{
  "rules": [{ "slack-api:hynek@imbue-ai": ["slack-read-all"] }],
  "schemas": {
    "slack-api:hynek@imbue-ai": {
      "allOf": [
        { "$ref": "#/$defs/slack-api" },
        {
          "properties": {
            "customMetadata": {
              "type": "object",
              "properties": { "account": { "const": "hynek@imbue-ai" } },
              "required": ["account"]
            }
          },
          "required": ["customMetadata"]
        }
      ]
    }
  }
}
```

Detent stops at the first rule whose *scope* matches, and a request made with
another account does not match this one, so per-account rules simply stack.

The `<scope>:<account>` **name is only a naming convention** -- a stable,
human-readable identifier -- and is never parsed: both a detent scope name and
an account may legitimately contain a colon. Everything that needs to know what
a rule grants inspects the *schema structure* instead (the `$ref` to the base
scope next to the `customMetadata.account` gate).

The name is still required to be *unique* per (scope, account) pair, since the
gateway merges rules by key, so the scope half is percent-escaped (`%` -> `%25`,
then `:` -> `%3A`) before the two are joined. That makes the mapping injective
whatever either half contains -- and it is the identity for every scope name the
catalog ships, so keys read exactly as above. The account is the last field and
is never escaped.
`imbue.mngr_latchkey.account_scopes` is the single owner of both sides of that
structure: `build_account_grant` composes a grant (key + permissions + backing
schema) and `list_account_grants` / `resolve_account_scope` /
`resolved_schema_names` read grants back.
`ServicesCatalog.list_service_account_grants` layers the catalog on top, which
is what every consumer (the Imbue Studio connectors page, the permission dialog's
pre-check, the revoke paths, and VPS credential sync) actually calls. The
gateway's `permission_requests` extension carries a JavaScript copy of the two
*generating* helpers (it computes a pending request's effect in-process), guarded
against drift by `account_scopes_test.py`; nothing on the JavaScript side reads
grants back.

Imbue Studio's own gateway-self scopes (`latchkey-self`, `minds-api-proxy-*`) stay
account-agnostic: latchkey attaches no account metadata to requests an
extension serves, so an account-gated schema would never match them.

## Data-format changes

A change to the shape of a host's `latchkey_permissions.json` that the readers
cannot absorb ships as a **permissions migration**
(`imbue.mngr_latchkey.migrations`). Migrations are per host, because that is
where the source of truth lives: each host's directory carries a
`permissions-format-version` stamp, one integer naming the format its policy is
written in, and a directory without one is at version 0. A host with a machine
of its own keeps the same stamp beside its policy in the machine's
`~/.latchkey`, where it is the source of truth; every push of the policy carries
the stamp of the copy it was taken from, and every read adopts the machine's
stamp with the policy. (It is a different file from upstream's
`data-format-version`, which sits in the same directories and stamps the
credential store.)

A migration is a `PermissionsMigration` with a `version` (consecutive from 1)
and an `apply(permissions, context)` that takes the parsed policy
(`LatchkeyPermissionsConfig`) as the version below wrote it and returns it as
its own version writes it. The `PermissionsMigrationContext` names the desktop
running the migration (its device id). The runner does the reading, writing
and stamping.
The build's migrations are listed in `migrations/runner.py`
(`PERMISSIONS_MIGRATIONS`), and the version the last one ends in is what a
policy this build creates is stamped with, so a fresh file is never migrated.

The runner (`migrate_permissions`) compares a host's stamp against the build's
and applies the migrations above it in order, feeding each the last one's
result and re-stamping after each, so a failure leaves the stamp at the last
step that completed. It runs:

- for a host with a machine of its own, right after the machine's policy has
  been adopted -- by `MachineCredentials.refresh` and by the provisioning pass
  -- and the migrated policy is handed back to the machine, stamp and all, in
  one command (`migrate_permissions_and_push`). So a machine is never left
  holding a policy this build has read but cannot edit, and a second computer
  that reads the machine afterwards finds it already migrated.
- for a host without one (a local host, or a remote host no provisioning pass
  from this computer has reached), in place, when `mngr latchkey forward`
  starts and before the gateway that reads the file does.

The stamp is written after the policy it describes, on this computer and on the
machine alike, so a failure between the two re-runs the migration rather than
skipping it: a migration must leave a policy already in its target shape alone.

The migrations so far:

1. File-sharing grants name the desktop whose file they share. Each
   `minds-file-server-<access>-<path>` gains a twin
   `minds-file-server-<access>-<device id>:<path>`, whose URL pattern sits
   under the device id. A policy from before was granted by the only desktop
   there was, so the twins name the desktop migrating it. The original grant
   stays beside its twin, so a workspace built against the device-less URL
   keeps reaching what it was given; a later migration deletes these once no
   supported workspace uses that URL.

A policy stamped *newer* than a build knows is refused rather than read: a build
that does not know a format cannot edit a policy in it without corrupting it. A
refresh raises `PermissionsFormatNewerError` (the Permissions tab says so),
while the provisioning pass and the forward's startup sweep log a warning and
leave the policy as it is, since a gateway has to be wired whichever build wrote
it. A machine's policy stamped newer is not copied over this computer's copy
either, by a refresh or by a pass: the copy and its stamp stay as they were,
which is what this computer's gateway goes on enforcing, and nothing is pushed
on top of the machine's policy. What the machine answered is kept beside the
copy (`machine-permissions-in-newer-format.json`, with its format in
`machine-permissions-format-version`) until a read finds the machine's policy
in a format this build knows; `host_policy_path_to_show` and
`read_host_policy_format_version` answer the file and the format a caller
shows. An older build's *edits* to such a policy are not guarded against: the
user's computers are assumed to run builds no further apart than one can
migrate.

---

# Reference

The sections below are deeper detail for power users, front-end authors,
and embedders. Most callers only need the CLI above.

## Gateway HTTP extensions

`mngr latchkey forward` drops four desktop-only `.mjs` extensions into
`<latchkey-directory>/extensions/` (the three below, and `device_list.mjs`,
described under [Desktops](#desktops)). The [doorway](../doorway/README.md)
carries its own copy of each, which a test here holds identical to this
package's (`doorway_alignment_test.py`), so a change to one is made to both.
Two of them read `services.json` and `workspace_permissions.json` from beside
themselves, or from the directory `DOORWAY_EXTENSION_DATA_DIRECTORY` names when
their host sets it. All expose plain HTTP endpoints
on the gateway's listen port and authenticate the caller via two
headers:

* `X-Latchkey-Gateway-Password: <password>` -- the gateway listen
  password from `mngr latchkey gateway-info`.
* `X-Latchkey-Gateway-Permissions-Override: <jwt>` -- a JWT minted
  for the permissions file you want the gateway to evaluate the
  request against. For full access to both extensions, use the JWT
  from `mngr latchkey admin-jwt`.

A shell client would typically wire these up once:

```sh
ADMIN_JWT=$(mngr latchkey admin-jwt)
eval "$(mngr latchkey gateway-info | jq -r '@text "GATEWAY_URL=\(.url); GATEWAY_PASSWORD=\(.password)"')"
auth=(-H "X-Latchkey-Gateway-Password: $GATEWAY_PASSWORD" -H "X-Latchkey-Gateway-Permissions-Override: $ADMIN_JWT")
```

### `permission-requests` extension

A pending-permission queue. Agents submit a request when they hit a
blocked service; UIs (the Imbue Studio desktop client, your own front-end)
consume the stream and approve/delete on resolution.

* `POST /permission-requests` with body
  `{"agent_id": "...", "rationale": "...", "type": "...", "payload": {...}}`,
  and optionally a filename-safe `request_id` of the caller's choosing (an id
  already pending is a 409), which is how one request keeps a single identity
  across the user's desktops: a remote host's machine assigns it before
  forwarding (see [Permission requests across desktops](#permission-requests-across-desktops)).
  These `type` values are accepted (`accounts` and `custom-service` are
  described in the extension's own header):
  * `"remote-execution"` -- lets every agent of the asking host run commands
    on the desktop this gateway runs on, through the desktop's
    `POST /api/v1/remote-execution/<device id>?program=<program>` route. The
    payload is `{}` for any program, or
    `{"program": "<bare name, or a path starting with / or ~/>"}` for one
    program; the effect is one `remote-execution-<device id>` or
    `remote-execution-<device id>:<program>` permission under `latchkey-self`,
    pinned by a `const` path to this desktop's route (so it is minted for
    `LATCHKEY_EXTENSION_LOCAL_DEVICE_ID` only, like file-sharing) and, for a
    program, requiring the URL's `program` query parameter to be exactly the
    program (detent's `queryParams`). The program is in the URL rather than
    the body because the gateway checks an extension route's permissions on
    its URL, method and headers alone. It takes no approve override.
    `imbue.mngr_latchkey.remote_execution` reads the names back.
  * `"predefined"` -- detent scope/permission grant for one signed-in
    account of the service, with payload
    `{"scope": "...", "permissions": ["...", ...], "account": "...",
    "proxy": true}`.
    The scope must be one named in the bundled `services.json` catalog,
    and each permission must be either one the catalog lists for that
    scope or the catch-all `any`. `account` is the latchkey account the
    grant applies to (the unnamed default account is the empty string);
    it is optional, and an agent that does not know which account to use
    omits it. A request with no account has an **empty** `effect` -- it
    can only be resolved by a client that names the chosen account in the
    approve override body (see below), which is what the Imbue Studio dialog
    does after the user picks or signs one in.

    An optional `"proxy": true` asks Imbue Studio to also send the service's
    requests out through the user's computer once the grant is approved: the
    computer that approves the request is put first on the service's
    [desktop egress route](#the-rules-file). The user decides in the approval
    dialog, and a request cannot name a route or any other computer. The
    extension only checks that `proxy` is a boolean (anything else is a 400)
    and stores `true`; `false`, `null` and an absent `proxy` store nothing.
    It never acts on it: like a file-sharing `sync` it is not a permission,
    so it does not enter the `effect`. A `custom-service` payload takes the
    same optional `proxy`, for the service the request connects.
  * `"file-sharing"` -- access to one path through the `minds-api-proxy`
    extension, with payload `{"path": "<absolute-path>", "access":
    "READ"|"WRITE"}`. The path must be absolute (or start with `~`, which is
    expanded) and free of `..` segments. An optional `"sync": {"conflict":
    "NEWER"|"THIS_COMPUTER"|"WORKSPACE"}` (`conflict` itself optional,
    defaulting to `NEWER`) asks Imbue Studio to also keep a synchronized copy of
    the folder on the workspace's machine once the grant is approved. The
    extension validates and stores it but never acts on it: a sync is not
    a permission, so it does not enter the `effect`.

    The path is always on the desktop the gateway runs on: the grant is
    minted for its own device id (`LATCHKEY_EXTENSION_LOCAL_DEVICE_ID`, set
    by the forward supervisor from `--device-id`), as a permission named
    `minds-file-server-<access>-<device id>:<path>` matching
    `/minds-api-proxy/api/v1/files/<device id><path>`, which is where that
    desktop's file server serves the path. A desktop therefore never grants
    access to another desktop's files; a workspace asks a particular desktop
    by sending the request there (the `X-Latchkey-Device` header, see
    [Desktops](#desktops)). A gateway without a device id refuses
    file-sharing requests with a 503. `imbue.mngr_latchkey.file_sharing`
    reads these names back. It also reads the names from before grants named
    a desktop (`minds-file-server-<access>-<path>`, matching
    `/minds-api-proxy/api/v1/files<path>`), which a policy that already holds
    them keeps but the extension never mints.

  The extension generates a `request_id` server-side, stores the
  caller-supplied fields plus the `target` permissions.json (taken
  from the extension context) and a precomputed `effect`
  (`{rules?, schemas?}`) that an approval would splice into
  `target`, stamps the filing time as `created_at` (ISO-8601 UTC),
  and returns the full persisted record. Available to agents.
* `GET /permission-requests` returns the current queue as
  newline-delimited JSON. Each line carries the full persisted
  shape. Add `?follow=true` to keep the connection open and stream
  every newly-POSTed request as it arrives, and a line
  `{"event": "deleted", "request_id": "..."}` for every request that stops
  being pending through the extension (approved, or deleted). Available to
  the admin.
* `POST /permission-requests/approve/<request_id>` approves the
  named request: the extension reads it, splices its `effect` into
  its `target` permissions.json (creating the file if missing,
  merging rules by scope key and schemas by name), then removes the
  pending request file. Returns `200` with `{request_id, target,
  applied}` where `applied` is the freshly-rewritten permissions
  file. Available to the admin.

  An optional JSON body overrides what the approval grants, recomputing
  the effect from the user's choices: `{"account": "...",
  "permissions": [...]}` for a `predefined` request (the permission list
  is optional), `{"path": "..."}` for `file-sharing`, and
  `{"permissions": [...], "target_workspace_id": ...}` for `workspace`.
* `DELETE /permission-requests/<request_id>` removes a single pending
  request without applying its effect. UIs call this on deny so a
  fresh `?follow=true` consumer never sees the resolved request
  again. Available to the admin, and to every agent for the ids it was told
  (the baseline grants it, so a remote host's machine can withdraw a request
  one desktop answered from the others, and an agent can withdraw its own).

Pending requests are stored as one JSON file per request under
`<latchkey-directory>/permission_requests/v3/`. The `v3` segment is
the on-disk schema version; future shape changes get a new directory
rather than trying to migrate files in place (`v3` introduced the
per-account `predefined` payload).

### `minds-api-proxy` extension

Transparent HTTP reverse proxy from the gateway to an embedder-supplied
"Minds API" base URL.

* `ANY /minds-api-proxy` forwards to `<minds-api>/`.
* `ANY /minds-api-proxy/<rest>...` forwards to
  `<minds-api>/<rest>...`, preserving the inbound method, query
  string, headers (minus hop-by-hop entries and the gateway-internal
  password / permissions-override headers), and body. The upstream
  response status, headers, and body stream straight back.

The upstream base URL is read from the
`LATCHKEY_EXTENSION_MINDS_API_URL` env var on every request. If the
var is unset/empty/unparseable the proxy responds 503 with a JSON
error body. There is no in-process cache to invalidate: an embedder
that needs to repoint the proxy at a new upstream simply respawns
the gateway (or the `mngr latchkey forward` supervisor that owns it)
with a fresh value for the env var.

The proxy authenticates *to* the upstream Minds API on behalf of the
agent. When `LATCHKEY_EXTENSION_MINDS_API_KEY` is set, the proxy
overwrites the inbound `Authorization` header with
`Bearer <LATCHKEY_EXTENSION_MINDS_API_KEY>` before forwarding. Agents
therefore never see the key, and an agent that tries to spoof an
`Authorization` header has its value dropped on the floor. When the
env var is unset, the inbound `Authorization` value is forwarded
unchanged (useful for tests / local fixtures that do not bother
stubbing the key; the upstream will simply 401 the request).

Other than the `Authorization` overwrite, the extension performs no
authentication of its own beyond the gateway's normal permission
check (against the synthetic `latchkey-self.invalid` URL). Restricting
which paths an agent can reach through the proxy is therefore a job
for the agent's `latchkey_permissions.json`.

### Remote desktop-gateway proxy extension

Remote workspaces reach the VPS-resident gateway at
`http://host.docker.internal:1989`: the gateway binds the VPS's docker bridge
address (never a public interface), and the workspace container resolves that
name to it because the VPS provider creates every container with the matching
`--add-host` mapping. It is the same fixed port local workspaces use on their
own loopback. Provisioning also loads an nftables policy on the VPS (table
`inet mngr_bridge_services`, boot-persistent through a systemd oneshot) that
drops traffic to the gateway's port unless it arrives on the docker bridge
interface or on loopback; without it Linux would deliver a packet for the
bridge address that reached the public interface to the bound socket all the
same. The same policy
drops any other new connection arriving from the docker bridge, so that
port is all the workspace can reach on its VPS (not its sshd, for one).
Third-party requests terminate there so the VPS can inject the credentials its
own store holds. The VPS gateway loads one dedicated `desktop_gateway_proxy.mjs`
extension for the endpoint families whose state remains on the user's
computers: `/permissions`, `/permission-requests`, and `/minds-api-proxy`
(including all subpaths), plus `/devices`. It forwards those requests to a
desktop gateway over that desktop's own reverse tunnel, authenticating the hop
with the desktop's own gateway password and a desktop-target permissions JWT
it minted for this host -- both of which *replace* whatever the caller sent,
since the caller's password authenticates it to the VPS gateway and its
override would let it choose the policy the desktop evaluates it against.
Native VPS requests carry no override and are authorized by the machine's own
`~/.latchkey/permissions.json`. On a machine that runs the `mngr-latchkey`
package that file is seeded at provisioning, then rewritten by the full
permission snapshot the desktop pushes on every edit; a machine that runs the
doorway keeps and changes it itself (see [A machine that keeps a policy of its own](#a-machine-that-keeps-a-policy-of-its-own)
and the [doorway's README](../doorway/README.md)). A
`GET /permissions/self` that names no desktop is not forwarded: the VPS gateway
answers it from that file, the policy in force for the caller, so reading it
needs no desktop. Which desktop a request goes to is described under
[Desktops](#desktops).

The workspace therefore always has one gateway URL and one agent-side skill.
If the user's computer is offline, third-party calls through the VPS gateway
continue to work, and so does an agent reading its own permissions
(`GET /permissions/self`), while the other desktop-owned extension routes fail
with a clear HTTP 503 (no desktop connected) or 502 (a desktop that stopped
answering) response.
That includes calls carrying an *expiring* credential -- an OAuth connection or
Zoom: the store the VPS gateway runs on is the machine's own, so it renews the
tokens in it itself rather than waiting for the desktop to (see
[Machine stores](#machine-stores)).

### Desktops

Every one of the user's computers running `mngr latchkey forward` is a
*desktop* to the machines it connects to, and each keeps a tunnel of its own to
each of them, so two desktops running at once never contend for one. On every
discovery cycle the forward supervisor asks the machine's sshd for a loopback
port of this desktop's own (`setup_reverse_tunnel` with a dynamic remote port),
and announces itself: with the doorway's `devices/announce` operation
(`POST doorway/v1/devices/announce`, the record as its JSON body) to a machine
whose last read [named `devices.announce`](#operations-a-machine-names), and
with `mngr-latchkey announce-device` to any other. A machine that named the
operation and has since been taken back to the `mngr-latchkey` package answers
that it runs no doorway; the forward then records it as naming no operation
and sends the document. A machine whose doorway has since been replaced by one
that does not serve the operation answers 404 at its path; the forward then
takes that one operation off the record, leaves the other names as they are,
and sends the document. Either way the machine keeps one record per
desktop in its RAM-backed devices directory (`/run/mngr-latchkey/devices/`
under the `mngr-latchkey` package), named `<device id>.json` and carrying

```json
{
  "device_id": "host-3f9c...",
  "hostname": "laptop.local",
  "port": 41988,
  "gateway_password": "<this desktop gateway's listen password>",
  "permissions_override": "<a JWT naming this host's permissions file on that desktop>"
}
```

(`imbue.mngr_latchkey.devices.DeviceRecord` is the one owner of that shape).
The record's modification time says when the desktop was last heard from, and
the extension reports it rather than judging it: `/devices` gives each
desktop's `last_seen_at` beside the interval a connected desktop refreshes its
record at (`DEVICE_ANNOUNCEMENT_INTERVAL_SECONDS`, the discovery cycle), so a
caller can read a record's age for itself, and a request goes to the desktop
it names, or to the most recently announced one, whatever that record's age.
What retires a desktop that went to sleep, offline or quit is its tunnel, not
its record: the package ships an sshd drop-in (`ClientAliveInterval 30`,
`ClientAliveCountMax 3`) so the machine's sshd drops a session that stops
answering probes within 90 seconds, and the forwarded port with it, after
which a request for that desktop is refused at once (a 502 naming the desktop)
instead of hanging on a channel that never opens. Since every connected
desktop keeps announcing, the most recently announced one is a live one
whenever any desktop is connected. The extension reads the directory on every
request, so a desktop arriving or leaving takes effect without a gateway
restart, and a repaired tunnel's new port reaches the machine with the next
announcement. The records live in RAM because each carries that desktop's
secrets, which are not the machine's to keep on its disk; a reboot wipes them
with the tunnels, and the next
announcement from a connected desktop recreates its record. The device id is
the one the desktop app identifies this install by; a standalone forward uses
the mngr local host id, which the earliest installs of the desktop app adopted
as their device id.

The extension exposes the desktops it knows and lets a caller pick among them:

* `GET /devices` answers `{"devices": [{"device_id", "hostname",
  "last_seen_at"}, ...], "announcement_interval_seconds": 30}`, most recently
  seen first. It is granted to every agent by the baseline
  (`latchkey-self-read-devices`), so a workspace can learn which desktops
  exist before it addresses one.
* An `X-Latchkey-Device` header on a `/permissions`, `/permission-requests`
  or `/minds-api-proxy` request names where it goes. That holds for all three
  on a machine that runs the `mngr-latchkey` package. A machine that runs the
  doorway answers what it serves under `/permission-requests` and
  `/permissions` itself, from the requests and the policy it keeps, and
  forwards one request of those two: a `GET /permissions/self` that names a
  desktop (see
  [A machine that keeps a policy of its own](#a-machine-that-keeps-a-policy-of-its-own)
  and the [doorway's README](../doorway/README.md)). The header is read like
  this:
  * absent: the most recently announced desktop, which is what every
    workspace built before the header did (503 when none has ever announced
    itself) -- except `GET /permissions/self`, which the VPS gateway answers
    itself;
  * one device id: that desktop (503 for one the gateway does not know);
  * `*`: every desktop the gateway knows, or a comma-separated list of device
    ids: each named desktop the gateway knows (the others are ignored). When
    that comes down to no desktop, the answer is 503, as for a request without
    the header when no desktop has announced itself. When it comes down to
    exactly one desktop, the request is forwarded to it and
    its response relayed as is, streaming included. Otherwise the request goes
    to every target (the body read whole first, since it is sent once per
    desktop, and so at most 1 MiB: a longer one is a 413 that reaches no
    desktop) and the answer is `200` with the responses side by side:
    `{"responses": [{"device_id", "hostname", "status", "content_type",
    "body"}, ...]}`, where a desktop
    that could not be reached, or that answered more than 1 MiB, contributes
    an entry carrying an `error` and the status `502` instead of a body. Such an
    aggregated answer, and only it, carries the response header
    `X-Latchkey-Multiple-Desktops-Matched: true`, so a caller can tell it from
    a single desktop's response without inspecting the body. A streaming
    request (`?follow=true`) is only ever forwarded to a single desktop.

The desktop gateway does not load this extension: it serves the desktop-owned
routes itself and ignores the header, and a small `device_list.mjs` extension
answers `/devices` there with the desktop it runs on as the one device
(`LATCHKEY_EXTENSION_LOCAL_DEVICE_ID` and `..._HOSTNAME`, set by the forward
supervisor from its `--device-id` and the hostname). Since a machine that
resolves the header to one desktop answers with that desktop's own response,
a workspace asks about desktops and addresses them the same way whether its
gateway runs on a machine or on the desktop.

Desktop egress reads the same records: the curl router sends a routed request
to a desktop over that desktop's tunnel and with the pair its record carries,
exactly as the extension forwards a request. It never takes the header: which
desktop it picks is said by the service's route in
[the rules file](#the-rules-file), whose hops name desktops by these device
ids.

### Permission requests across desktops

This section describes a machine that runs the `mngr-latchkey` package. A
machine that runs the doorway keeps its agents' permission requests itself,
takes the answer to each through its own operations, forwards none of them to
a desktop, and tells each connected desktop when they change (see
[A machine that keeps a policy of its own](#a-machine-that-keeps-a-policy-of-its-own)
and the [doorway's README](../doorway/README.md)).

A permission request outlives the desktops it was sent to: the user answers it
on whichever desktop they are at, and a desktop that was offline when it was
filed shows it the next time it connects. `POST /permission-requests` is
therefore the one forwarded request the machine takes part in:

* The machine assigns the request its id before forwarding and puts it in the
  body as `request_id` (a body that already carries one is a 400), so every
  desktop the header names files the same request under the same id. Agents
  send `X-Latchkey-Device: *` to reach every desktop at once. The machine
  reads the request whole to do so, and each desktop's response to it to
  decide what to keep, so each may be at most 1 MiB whatever desktops the
  header names: a longer request is a 413 that is neither forwarded nor kept.
* The machine keeps a record of what the agent sent under
  `~/.latchkey/filed_permission_requests/v1/<request_id>.json`
  (`imbue.mngr_latchkey.filed_permission_requests.FiledPermissionRequest`):
  the agent's body as sent, the desktops it was for (`"*"` or the device ids
  the header named, known to the machine or not) and when it was filed. The
  machine validates nothing: the record is kept when some desktop accepted the
  request (a 2xx), or when no desktop could be reached to judge it, and
  dropped when every desktop that answered refused it.
* The answer to the agent is the one every forwarded request gets for the
  header's shape, except that a request that reached no desktop at all is a
  503 saying that the request was kept on the machine for the desktops to pick
  up when they next connect. (One that reached only an unreachable desktop is
  kept too, and answered with that desktop's 502 as any request would be.)
* Every answer the machine composes rather than relays -- the responses side
  by side, that 503, that 502 -- opens with the `request_id` the machine
  assigned, the `request_type` (the body's `type`, under the name the desktops
  file it as), the `rationale` and the `payload` (each `null` when the body
  lacks it), ahead of its other fields, so a parser of the agent's output
  learns what was filed and under which id whatever the desktops said. The one
  desktop's own response is relayed untouched: accepted, it carries all of that
  itself.
* A desktop that answers the request runs `mngr-latchkey forget-request` on
  the machine, which drops the record and sends `DELETE
  /permission-requests/<request_id>` with `X-Latchkey-Device: *` through the
  machine's own gateway, so every connected desktop drops its copy too (its
  follow stream carries the deletion to its UI). The hop to each desktop
  presents the pair the desktop announced, whose JWT names the host's own
  permissions file, so that file's baseline grants the DELETE. The same
  DELETE, forwarded from an agent, also drops the machine's record.
* A desktop syncs against the records when a machine first appears to it and
  periodically afterwards (`mngr-latchkey list-requests`): a record for this
  desktop it does not hold is filed on its own gateway under the record's id,
  with the host's permissions file as the target, and the gateway judges the
  body exactly as it would have live; a request it holds for the host that the
  machine no longer keeps was answered on another desktop and is dropped; a
  body its gateway refuses is one no desktop will ever take, so the machine is
  asked to forget it. (Imbue Studio's
  `imbue.minds.desktop_client.latchkey.machine_request_sync` does this.)

A file-sharing request names one desktop by nature (the path is on that
desktop's disk), so it is addressed to one desktop rather than broadcast; the
record then names that desktop, and only it files the request when it syncs.

### `permissions` extension

Reads and edits a detent permissions file at a caller-supplied path.
The gateway is launched with the environment variable
`LATCHKEY_EXTENSION_PERMISSIONS_ROOT` pointing at this package's data
directory; any `path` query parameter that resolves outside that
root is rejected with HTTP 403.

* `GET /permissions?path=<file>` returns the full permissions file.
* `GET /permissions/available` returns the full permission catalog as
  a JSON object keyed by raw service name. Each value is an array of
  scope entries (a single service may expose more than one scope), each
  with the shape `{"scope": "<schema_name>", "display_name": "...",
  "description": "...", "permissions": [{"name": "<schema_name>",
  "description": "..."}, ...]}`. The scope-level `description` and each
  permission's `description` carry detent's per-schema `$comment`
  summaries (both optional). A permission that is a protocol handshake
  every grant under its scope carries also has `"is_implicit": true`;
  the paragraph on implicit permissions below says what that means.
* `GET /permissions/available/<service_name>` returns the permission
  catalog entries for `<service_name>` (e.g. `slack`, `google-gmail`)
  as an array, using the same value shape, or 404 if the service is
  unknown. The catch-all `any` permission is always injected at index 0
  of every scope's `permissions` array, so a caller can always
  request unrestricted access under a known scope. This endpoint
  is backed by a `services.json` file (keyed by raw service name)
  that ships alongside the extension; the path query parameter
  is not consulted.
* `GET /permissions/rules?path=<file>&rule_key=<scope>` returns the
  rule for `<scope>`, or 404 if absent.
* `POST /permissions/rules?path=<file>&rule_key=<key>` with the body
  `{"permissions": ["slack-read-all", ...], "schemas": {"<name>": {...}}}`
  adds or replaces the rule for `<key>`. `schemas` is optional and is
  merged by name into the file's `schemas` object; everything else in
  the file is preserved verbatim. The target file (and any missing
  parent directories, e.g. `hosts/<host_id>/`) is created if it does
  not yet exist.

  The extension never synthesizes schemas and never interprets
  `<key>`, so a caller whose key is not a name detent already knows (a
  built-in schema, or one already defined in the file) **must** define
  it here. That is how per-account grants are written: their key names a
  generated schema composed by
  `imbue.mngr_latchkey.account_scopes.build_account_grant`, which owns
  that shape (see [Per-account grants](#per-account-grants)).
* `DELETE /permissions/rules?path=<file>&rule_key=<scope>` removes
  the named rule.

The `services.json` catalog is generated from detent's built-in request
schemas; do not edit it by hand. Regenerate it against a detent checkout
with:

```sh
uv run python libs/mngr_latchkey/scripts/generate_services_json.py \
  --detent-root /path/to/detent
```

Display names and the service ordering are editorial metadata detent does
not carry; they live as curated constants in that script.

So is which permissions are *implicit*. A hosted MCP service's
`<service>-mcp-session` permission (the `initialize`, `tools/list` and `ping`
calls), Fastmail's JMAP `fastmail-session` and its DAV `fastmail-dav-discover`
are protocol handshakes: no client can skip them, they grant no content on
their own, and a rule holding only narrower permissions is one the agent
cannot use. The generator marks them `"is_implicit": true`;
`ServicePermissionInfo` keeps them out of the grantable `permission_schemas`
(so no dialog or toggle offers them) and lists them under
`implicit_permission_schemas`, and every writer of a grant built from chosen
permissions (the dialog and the Permissions tab toggle) goes through
`ServicePermissionInfo.with_implicit_permissions`, which appends them to any
non-empty permission set and leaves an empty one empty. An agent may
still name one in a permission request (the gateway accepts every catalog
permission); it is simply not offered as a choice.

Services hidden from agents (`core.HIDDEN_BUILTIN_SERVICES`, currently
`notion` and `google-chat`) are left out of the catalog: latchkey never
injects their credentials, so an entry for one would only offer grants that
can never be used. The generator skips them, so the catalog and the gateway's
`settings.hideBuiltinServices` cannot drift apart.

`services.json` also carries Imbue Studio's own *additional* (custom) services --
ones detent has no schemas for, currently `claude.ai`. Their definitions are
hand-maintained in `imbue/mngr_latchkey/additional_services.json` (a
`display_name`, a `registration`, the single Detent `scope` it exposes with an
inline scope `schema`, and its grantable `permissions`, each with an inline
`schema`), and the generator *folds their catalog entries into* `services.json`.
That way every reader of the catalog -- `ServicesCatalog` and both gateway
extensions -- works from one file in one shape and never has to know which of
the two sources a service came from.

`registration` is written in **latchkey's own shape**: it is the object that
lands verbatim under `registeredServices.<name>` in latchkey's `config.json`,
so a service is described here exactly as `latchkey services register` would
persist it. Nothing on the Python side models or validates its contents --
latchkey owns that schema and checks it when it loads the config -- so adding
a service, or picking up a field a later latchkey adds, is a data-only change.

For `claude-ai` that is a `baseApiUrl` plus a `loginUrl` and a `loginFlow`,
which give it a `latchkey auth browser` sign-in (latchkey ships these generic
flows so a service outside its builtin catalog can still be signed into).
`claude-ai` uses `cookie-capture`, which finishes once the named cookies have
been set and stores them as a `Cookie` header -- for claude.ai, the single
`sessionKey` cookie, scoped by `cookieUrl` to claude.ai itself because sign-in
may start on another host. A service registered with only a `baseApiUrl` can
be authenticated by hand with `latchkey auth set` instead.

Because a custom scope is not a detent builtin, its schemas have to reach the
gateway's permission check. They are **inlined into every permissions file
Imbue Studio writes**: the agent baseline (`baseline_permissions.ADDITIONAL_SERVICE_SCHEMAS`)
carries them, and `agent_setup.reconcile_baseline_permissions` refreshes them on
files that already exist, so the bundled definition always wins over a stale
copy. Granting a custom scope is then a plain rule write against a file that
already defines the scope.

Inlining rather than sharing one file via detent's `include` is deliberate.
Detent resolves an `include` relative to the directory of the file that
references it, and a host's permissions file is reachable through several
directories -- its canonical `hosts/<host_id>/` path, the opaque handle in
`permissions/` that a desktop workspace's JWT names, and
`~/.latchkey/permissions.json` on a VPS. A shared file would have to be copied
next to each of them, and an include that fails to resolve fails the *whole*
permission check for that host, not just the rule that needed it. A
self-contained file has nothing to resolve.

`imbue.mngr_latchkey.additional_services` is the single Python chokepoint for
the file. It exposes the registration entries, the merged detent schemas the
baseline inlines, and the catalog projection the generator folds into
`services.json`. No gateway extension reads it -- they only read
`services.json`.

The registration entries are Imbue Studio's half of latchkey's own `config.json`:
`core.merge_minds_latchkey_config` read-merges them into the file's
`registeredServices` block (alongside `settings.hideBuiltinServices`) rather
than shelling out to `latchkey services register`, which cannot update a
registration that already exists. That merge runs for **every** gateway that
serves Imbue Studio agents -- the desktop one at `initialize()` and each gateway spawn,
and a VPS one during remote provisioning. It has to: the registration is what
lets a gateway resolve a request to a custom service at all, so a VPS holding
the synchronized credentials but not the registration would silently never
inject them.

The user-created custom services (`imbue.mngr_latchkey.custom_services`) live
in the same block but belong to one machine each: the desktop's `config.json`
registers the ones on this computer's own machine, and each remote machine's
`~/.latchkey/config.json` registers its own, mirrored in its machine store (see
[Machine stores](#machine-stores)). A push that changes a machine's set reads
the machine's config first and installs it again with the one entry added or
removed, so what another of the user's computers registered on the machine
since this one last looked is kept; only the moment between that read and the
push is open to a second computer's change. A computer still on a build from
before this one pushes its own idea of the file instead, so until it upgrades
its connects can drop what a newer computer registered on the machine (the
machine's gateway then answers that no service matches, and the next connect
or approval from the newer computer registers it again). The desktop gateway's
`services.json` is materialized from the union of every machine's custom
services (`core.custom_service_registration_entries_of_every_machine`), since
the requests a remote machine's gateway forwards here name that machine's
services; `ServicesCatalog(is_including_every_machine=True)` reads the same
union, while a catalog over one store names that machine's alone; either one
also names the services of the pinned [latchkey plugins](#latchkey-plugins).

A typical end-to-end shell flow:

```sh
# Stream pending requests as they come in.
curl -N "${auth[@]}" "$GATEWAY_URL/permission-requests?follow=true"

# Grant the agent slack-read-all for one Slack account on its host's
# permissions file. Grants are per account, so the rule names a generated
# schema that gates the built-in slack-api scope on that account -- and the
# caller, not the gateway, defines it.
HOST_PERMS=$MNGR_LATCHKEY_DIRECTORY/mngr_latchkey/hosts/$HOST_ID/latchkey_permissions.json
RULE_KEY='slack-api:hynek@imbue-ai'
curl -X POST "${auth[@]}" -H "Content-Type: application/json" \
  -d '{"permissions": ["slack-read-all"],
       "schemas": {"slack-api:hynek@imbue-ai": {"allOf": [
         {"$ref": "#/$defs/slack-api"},
         {"properties": {"customMetadata": {"type": "object",
            "properties": {"account": {"const": "hynek@imbue-ai"}},
            "required": ["account"]}},
          "required": ["customMetadata"]}]}}}' \
  "$GATEWAY_URL/permissions/rules?path=$HOST_PERMS&rule_key=$RULE_KEY"

# Clear the pending request now that it has been resolved.
curl -X DELETE "${auth[@]}" "$GATEWAY_URL/permission-requests/$REQUEST_ID"
```

## Embedding

Embedders (such as the Imbue Studio desktop client) want exactly one
``mngr latchkey forward`` per latchkey directory, running only while they
do. The :class:`LatchkeyForwardSupervisor` does exactly that:

```python
import os

from imbue.mngr_latchkey.forward_supervisor import LatchkeyForwardSupervisor

supervisor = LatchkeyForwardSupervisor(
    mngr_binary="/path/to/mngr",          # default: ``mngr`` on PATH
    latchkey_binary="/path/to/latchkey",  # default: ``latchkey`` on PATH
    latchkey_directory=root_dir,
    parent_pid=os.getpid(),               # the forward exits when we are gone
)
supervisor.restart()  # replaces a stale owner an earlier run left behind
# ... do whatever the embedder does ...
supervisor.stop()  # tears down the forward, the gateway, and every tunnel
```

The forward is a child of the embedder, not a detached daemon: ``stop()`` on
the embedder's teardown is the clean path, ``parent_pid`` covers the embedder
dying without one, and ``restart()`` on the next start replaces whatever both
missed.

## Python API

Every CLI subcommand is a thin wrapper around the library; the library
remains importable for embedders such as the Imbue Studio desktop client.

```python
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.agent_setup import (
    LatchkeyGatewayLocation,
    prepare_agent_latchkey,
    finalize_host_permissions,
)
from imbue.mngr_latchkey.discovery import (
    LatchkeyDiscoveryHandler,
    LatchkeyDestructionHandler,
)
from imbue.mngr_forward.ssh_tunnel import SSHTunnelManager

latchkey = Latchkey(
    latchkey_binary="/path/to/latchkey",  # default: "latchkey" on PATH
    latchkey_directory=root_dir,
)
latchkey.initialize()

# (a) Pre-create env vars + opaque permissions handle for a new host.
setup = prepare_agent_latchkey(
    latchkey,
    is_tunneled=True,
    gateway_location=LatchkeyGatewayLocation.VPS,
)
# setup.env: LATCHKEY_GATEWAY[_PASSWORD,_DISABLE_COUNTING]
# Desktop-gateway setups also include LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE.
# LATCHKEY_GATEWAY is a constant per location: http://127.0.0.1:1989 for a
# desktop gateway (reverse-tunneled in), http://host.docker.internal:1989 for
# a VPS gateway (reached over the container's docker bridge).
# Discovery realizes the desktop or VPS location selected before creation.
# setup.opaque_permissions_path: pass to finalize_host_permissions later

# ... mngr create returns the canonical host id ...

# (b) Point the opaque handle at the canonical host permissions path.
finalize_host_permissions(latchkey, setup.opaque_permissions_path, host_id)
# Raises LatchkeyStoreError on failure -- callers decide whether to abort
# or just surface a warning.

# (c) Plug the discovery and destruction handlers into your agent
# discovery stream so reverse tunnels are opened on discovery and
# closed on destruction.
tunnel_manager = SSHTunnelManager()
tunnel_manager.start_reverse_tunnel_health_check()
on_discovered = LatchkeyDiscoveryHandler(
    latchkey=latchkey, tunnel_manager=tunnel_manager, concurrency_group=cg
)
on_destroyed = LatchkeyDestructionHandler(tunnel_manager=tunnel_manager)
```

The `latchkey_directory` is used both as the upstream `LATCHKEY_DIRECTORY`
for spawned `latchkey` subprocesses and as the root of this package's own
metadata subdirectory (`<latchkey_directory>/mngr_latchkey/`, accessible
via `Latchkey.plugin_data_dir`).

### Storing user-supplied credentials

Services with no browser sign-in report an example of the command that
stores their credentials, each value the caller must supply written as an
angle-bracketed placeholder (`LatchkeyServiceInfo.set_credentials_example`,
e.g. `latchkey auth set-nocurl aws <access-key-id> <secret-access-key>`).
`imbue.mngr_latchkey.credential_commands` turns such an example into a
fillable form and back into a runnable command, so an embedder can collect
the values in its own UI instead of sending the user to a terminal:

```python
from imbue.mngr_latchkey.credential_commands import (
    build_credential_command_argv,
    parse_credential_command_example,
)

# Raises CredentialCommandError when the example is not a latchkey command,
# or has no placeholders (nothing to ask the user for).
parsed = parse_credential_command_example(service_info.set_credentials_example)
# parsed.parameters: one (name, label) pair per placeholder, to render as inputs

argv = build_credential_command_argv(
    parsed,
    {"access-key-id": "...", "secret-access-key": "..."},
    account,  # "" for latchkey's unnamed default account
)
is_success, detail = latchkey.auth_set_credentials("aws", argv)
```

The argv carries the user's secrets, so it is passed to the subprocess as a
list (never a shell string) and is never logged. `--account` is a *global*
latchkey option and is therefore placed before the subcommand rather than
after the example's own arguments. `auth set` stores whatever it is handed,
so callers should re-read `services_info` afterwards to find out whether
the credentials are actually usable.
