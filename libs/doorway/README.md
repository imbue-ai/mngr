# doorway

The doorway is the one service on a workspace's machine.
It runs the [latchkey](https://github.com/imbue-ai/latchkey) gateway inside its own process, and takes the place of the `latchkey gateway` process, its extension files and the shell commands a desktop drives a machine through.

The design is [`specs/web-desktop-consolidation/phase_7_the_doorway.md`](../../specs/web-desktop-consolidation/phase_7_the_doorway.md), and the plan it is a step of is [`specs/web-desktop-consolidation/spec.md`](../../specs/web-desktop-consolidation/spec.md).

This is a TypeScript project with no Python in it.
It runs on Node.js 20 or newer.
Its runtime dependencies are latchkey, three packages of the `hpke-js` family (`@hpke/core`, `@hpke/dhkem-x25519` and `@hpke/common`), which encrypt what travels on the signed listener, and `@imbue-ai/detent`, the permission library latchkey reads a policy with, which the doorway reads a grant for a number of requests with.
Each is pinned to one exact version, and detent to the one latchkey ships, so the doorway holds one copy of it.

## Roles

The doorway takes one argument, its role, and its configuration from its environment.

```sh
doorway desktop   # on the user's own computer, started by Imbue Studio
doorway machine   # on a workspace's outer VM, started by systemd
```

| | `desktop` | `machine` |
|---|---|---|
| Agents reach it on | A loopback port the caller names | The docker bridge address, port 1989 |
| The owner reaches it on | A socket the caller names, which only the user can open | The socket `/run/imbue-doorway/owner.sock`, which only root can open |
| A web client reaches it on | A second loopback port the caller names, for as long as the doorway runs | The docker bridge address, port 1990, while the workspace has web access |
| Its key and password come from | The environment | The machine's latchkey directory |
| Its gateway's extension files | `device_list`, `minds_api_proxy`, `permission_requests`, `permissions` | `desktop_gateway_proxy` |
| The agent routes it answers itself, ahead of those files | Filing and withdrawing a request of a workspace on this computer, and a machine's word that its requests changed | Filing and withdrawing a request, reading the caller's policy and what a service offers, and reading and starting the update of the machine's own doorway |

No owner route exists on an agent listener.
A request on an owner socket needs no credential: being able to open the socket is what makes it the owner's.
A page in a browser cannot open a socket file, and an agent in a workspace's container cannot reach it.
A web client's tab therefore reaches a doorway on its third listener, the signed listener, where every request is signed by the workspace's owner and encrypted to the doorway (see "The signed listener" below).

### The environment

Latchkey is configured by its `LATCHKEY_*` variables, as its own program is.
The doorway hands latchkey every `LATCHKEY_*` variable it was started with, and reads `LATCHKEY_DIRECTORY` (absolute) and `DOORWAY_MAX_BODY_SIZE_BYTES` itself.

The desktop role also reads:

| Variable | Meaning |
|---|---|
| `LATCHKEY_ENCRYPTION_KEY` | The key of the directory's credential store |
| `LATCHKEY_GATEWAY_LISTEN_PASSWORD` | The password every caller of the agent listener presents |
| `LATCHKEY_GATEWAY_LISTEN_HOST`, `LATCHKEY_GATEWAY_LISTEN_PORT` | Where the agent listener binds |
| `DOORWAY_OWNER_SOCKET_PATH` | The socket of the owner side, in a directory only the user can enter |
| `DOORWAY_HOSTS_DIRECTORY` | The directory that holds one directory for each host's policy, named by the host's id |
| `LATCHKEY_PERMISSIONS_CONFIG` | The permissions file of a request that names none |
| `DETENT_CUSTOM_METADATA` | This computer's device id, as latchkey's permission checks read it |
| `DOORWAY_EXTENSION_DATA_DIRECTORY` | Where `services.json` and `workspace_permissions.json` are |
| `DOORWAY_PARENT_PID` | The process whose end is the doorway's end |
| `LATCHKEY_EXTENSION_LOCAL_DEVICE_ID` | This computer's device id, which a grant for one of its features names |
| The other `LATCHKEY_EXTENSION_*` variables | What the extension files read, as under the gateway |
| `DOORWAY_SIGNED_LISTEN_PORT` | The port of the signed listener, on the host the agent listener binds. Optional, and set together with the next |
| `DOORWAY_ANSWER_KEY_PATH` | The file of the key answers on the signed listener are signed with (absolute). The doorway creates an Ed25519 key there on its first start, for the user alone |

A doorway that is started with neither of the last two has no signed listener.

The machine role reads `DOORWAY_RUNTIME_DIRECTORY`, `LATCHKEY_EXTENSION_DEVICES_DIR`, `DOORWAY_OWNER_SOCKET_PATH`, `DOORWAY_AGENT_LISTEN_PORT`, `DOORWAY_GENERATION_FILE` and `DOORWAY_PACKAGE_VERSION`, all of which its systemd unit sets.
It adds the machine's key and its gateway's password to what latchkey is handed, from the machine's files.
For its signed listener it also reads, all three required:

| Variable | Meaning |
|---|---|
| `DOORWAY_SIGNED_LISTEN_PORT` | The port of the signed listener, on the address the agent listener binds |
| `DOORWAY_AUTHORIZED_KEYS_PATH` | The `authorized_keys` file of the keys that may sign a request |
| `DOORWAY_ANSWER_KEY_PATH` | The file of the key answers on the signed listener are signed with (absolute). The doorway creates an Ed25519 key there on its first start, for root alone |

For the update of its own package it reads four more, all required and each an absolute path:

| Variable | Meaning |
|---|---|
| `DOORWAY_UPDATE_STATE_DIRECTORY` | The directory the updater keeps what its last run came to in, which the doorway reads |
| `DOORWAY_UPDATE_REQUEST_DIRECTORY` | The directory the doorway writes what a run is to do into, for the updater's unit |
| `DOORWAY_HEALTH_FILE` | The file of the health line (see "The update" below) |
| `DOORWAY_SYSTEMCTL_PATH` | The `systemctl` the updater's unit is started with |

## The owner side

`GET /doorway/v1/status` answers what the doorway is and whether it is serving:

```json
{
  "doorway_version": "0.1.0",
  "package_version": "0.1.0",
  "latchkey_version": "3.27.0",
  "generation": 2,
  "role": "machine",
  "operations": ["snapshot", "catalog", "credentials.add", "..."],
  "catalog_version": "9f2c1a…",
  "agent_listener": { "state": "SERVING", "reason": null },
  "signed_listener": {
    "state": "OPEN",
    "reason": null,
    "host_id": "host-0d0e5d8344bc4b019948c3c6266c573e",
    "answer_key": "ssh-ed25519 AAAAC3..."
  },
  "credential_store": "READABLE",
  "plugins": [{ "name": "strava", "state": "LOADED" }]
}
```

A doorway always serves its owner side.
It serves agents once it has a key, a password, an address to bind and a gateway it could build, and `agent_listener.reason` says which of those it lacks.
A doorway whose agent listener could not be bound tries it again every five seconds, in either role, and its status reads `SERVING` once it is.
`package_version` is the version of the package a machine's doorway was started from, which `update` answers as installed, and null on the user's computer, whose doorway the app ships.
`operations` names the owner operations the doorway serves, and `catalog_version` the version of its catalog, or null when no catalog can be built.
`signed_listener.state` is `OPEN`, `CLOSED`, or `NOT_SERVING` with a `reason`: `LISTEN_ADDRESS_MISSING`, `LISTEN_FAILED` or `ANSWER_KEY_UNREADABLE`.
`host_id` is the host whose requests a machine's listener accepts, and null on the user's computer, which serves many.
`answer_key` is the public half of the key answers are signed with, or null when it cannot be read.

On a machine the owner side also answers the five documents a desktop from before the operations sends (`POST /doorway/v1/legacy/<name>`), in the form the machine's shell commands answered them.
They are marked for removal: the owner's operations replace them.

- `read-state` answers what the machine holds, and names the operations the doorway serves in a line `OPERATIONS`, so that a desktop changes the machine through them.
  It leaves out the machine's policy (`PERMISSIONS_JSON`) once that policy is stamped format 2 or later, and still answers the stamp, the fingerprint and the rules file.
  A policy with an older stamp, or with none, is answered as the machine holds it, unless it holds the permission for every forwarded route (see "A machine's own policy" below).
- `apply-state` takes the gateway's password and the machine's key, each adopted and never replaced, the address the agent listener and the signed listener bind, and a rebuild of the gateway.
  For a machine that holds no key it also takes, with a new key, the removal of a credential store nobody can open; a machine that holds its key refuses that removal.
  It refuses a policy, a rules file, a credential, the clearing of one and a config, with nothing of the document applied and the reason: the machine's state is changed through its operations, and Imbue Studio on the computer that sent the document is to be updated.
- `announce-device` records a desktop, as `devices.announce` does.
- `list-requests` answers no request, and `forget-request` does nothing: a machine keeps its own requests, which `requests` and `requests.resolve` read and answer.

### The owner's operations

An operation is one request to a path under `/doorway/v1/` that the doorway carries out whole, so that a machine changes its own state when a client asks.
The design is [`specs/web-desktop-consolidation/phase_8_owner_operations.md`](../../specs/web-desktop-consolidation/phase_8_owner_operations.md), and what each takes and answers is in `src/operations/types.ts`.

| Operation | Request | What it does |
|---|---|---|
| `snapshot` | `GET snapshot` | Answers what the machine holds: its stored accounts, its grants, the grants that hold for a number of requests, the permissions of a computer's own features, each service's route, the format of its policy, and what its policy held for the user's computers before those grants left it. It holds no credential. |
| `catalog` | `GET catalog` | Answers what the machine's latchkey and plugins support: each service, its scopes and permissions, and how it is signed in to. A service the machine registered itself is answered with its registration: its origin, the header a typed value is sent under, and its browser sign-in with the flow's own parameters, which is all a desktop needs to run that sign-in. Its `version` is a digest of its content, which every snapshot names. |
| `credentials.add` | `POST credentials/add` | Stores one account, from values a user typed or from a bundle encrypted under a key made for that one delivery. |
| `credentials.clear` | `POST credentials/clear` | Signs one account out: clears its credential, removes its grants, and removes a registered service whose last account it was. |
| `credentials.check` | `POST credentials/check` | Asks a service, over the network, whether its stored accounts still work. It waits at most 15 seconds and changes nothing. |
| `services.register` | `POST services/register` | Registers a service the catalog does not ship, from its domain and either a browser sign-in or the header a typed value is sent under. |
| `services.remove` | `POST services/remove` | Removes a registered service that no account is stored for. |
| `policy.grant` | `POST policy/grant` | Sets what one account may do within one scope. With `proxy_device_id` it puts that computer first on the route of the scope's service in the same change. |
| `policy.toggle` | `POST policy/toggle` | Turns one permission of one account on or off. Turning one off needs no service of the catalog: the rule is found by its structure. |
| `policy.revoke` | `POST policy/revoke` | Removes every grant of one account of one service, and leaves the account stored. For a service the catalog no longer lists, it removes the grants under the scope named after the service, so a grant a snapshot shows can always be removed. |
| `policy.route` | `POST policy/route` | Sets where one service's requests leave from: the user's computers to try, in order, with `self` last for the machine itself. It writes the rules file alone, and a route of `self` alone takes the service out of it. |
| `requests` | `GET requests` | Answers the pending permission requests, oldest first, and the verdicts of the last day. |
| `requests.resolve` | `POST requests/resolve` | Gives one request its verdict, and writes the grant of a granted request for a third-party service in the same change. |
| `requests.grant-limited` | `POST requests/grant-limited` | Grants one request for a third-party service for a number of requests: the verdict is `GRANTED`, and the grant is kept beside the policy and never written into it. |
| `browser-state.export` | `POST browser-state/export` | Hands the machine's browser state out, encrypted under a key made for one sign-in, when the machine's owner chose to keep one. It answers that choice too, and changes nothing. |
| `browser-state.import` | `POST browser-state/import` | Takes a browser state back in place of the one the machine held, or removes the one it held, and records which of the two its owner chose. |
| `devices.announce` | `POST devices/announce` | Records one of the user's desktops as connected to the machine. |
| `devices` | `GET devices` | Answers each known desktop, and none of its secrets. |
| `update` | `GET update` | Answers what the machine holds of its doorway's own update: the version it runs, what it is doing, and how its last update ended. It is read from files, and reaches no network. The owner side starts no update: an agent in the workspace does (see "The update" below). |
| `machine.web-access` | `POST machine/web-access` | Says whether the workspace has web access, which is what opens and closes the signed listener for it. Answers `{"signed_listener": ...}` as the status holds it. |
| `machine.gateway-password` | `POST machine/gateway-password` | Gives a machine that holds none its gateway's password, and has the gateway built. Answers `{"agent_listener": ...}` as the status holds it. |

A read answers its own shape, and so does `browser-state.export`.
Every other operation but the two of the machine group answers `{"snapshot": ...}` as the machine stands afterwards, `services.register` also the name the service was registered under, `requests.resolve` and `requests.grant-limited` also the verdict, and `browser-state.import` also the choice it recorded.
The doorway carries out one operation that changes state at a time, in the order they arrive, and a document takes its turn among them.
A read is answered at once.
Every operation leaves the same state and answers the same when it is delivered twice.
A body is one JSON object of at most 64 KB, and of at most 6 MiB for `browser-state.import`.

**The two roles.**
A machine has one policy, in its latchkey directory, and serves every operation.
The user's computer has one credential store and one `config.json` for all its local workspaces, which the snapshot says with `is_store_shared`, and one policy for each workspace's host: `<DOORWAY_HOSTS_DIRECTORY>/<host id>/latchkey_permissions.json`.
A request to it names the host in the header `X-Doorway-Host`.
It refuses a request without the header, and a host whose directory records a machine of its own.
A grant for a host that has no policy file yet is written into the baseline every host starts from, so no policy holds a grant and no baseline.
It serves no `devices` operation, and answers the requests of the one host a call names.
It serves neither operation over a browser state, and its status names neither: its browser state is that computer's own, which may hold every cookie of the user's own browser, and is handed to nobody.
It serves no `update` either, and nothing of an update on its agent side: the app ships its doorway, and updates it with itself.
A machine's doorway ignores the header.

**A machine's browser state.**
A sign-in from the web runs in a browser away from the machine, and the machine can keep that browser between sign-ins: latchkey's `browser_state.json.enc` in its latchkey directory, under the machine's key.
It keeps one only when its owner chose that, which the file `browser_state_choice` beside it records as `KEEP` or `DISCARD`.
A machine with no such file was never asked, which an answer calls `UNSET`.
The design is section 4.6 of [`specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md`](../../specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md).

- `browser-state/export` takes `{"key"}`, a latchkey encryption key made for one sign-in, and answers `{"choice", "browser_state", "is_trimmed"}`.
  `browser_state` is the base64 of the state as a `browser_state.json.enc` under that key, and null unless the choice is `KEEP` and the machine holds a state it can read.
  The encrypted file it hands out is at most 2 MiB.
  A larger state is trimmed, no further than it takes, and `is_trimmed` says so: first the cookies whose expiry has passed are left out, then what one origin stored, one origin at a time and the largest first.
  A state whose cookies alone do not fit is not handed out, and the answer holds null with `is_trimmed` true.
- `browser-state/import` takes `{"key", "browser_state"}` and answers `{"snapshot", "choice"}`.
  With a state, the doorway opens it with the key, checks that it is an object whose `cookies` and `origins` are lists, writes it under the machine's key in place of the whole of what the machine held, and records `KEEP`.
  With null, it removes the state the machine held and records `DISCARD`.
  A state the key does not open, or that is not that object, is refused with `BROWSER_STATE_UNREADABLE`, and the machine keeps what it had.
  The encrypted file it takes is at most 4 MiB, and a larger one is refused with `BAD_REQUEST`.

A state under a sign-in's key is written only where a bundle of credentials is unpacked, and removed as soon as it is read.
Nothing the doorway logs holds a key or anything of a state.

**The update.**
A machine updates its own doorway when its workspace's update asks, from inside the workspace, from the package repository Imbue signs.
The design is [`specs/web-desktop-consolidation/phase_10_machine_update.md`](../../specs/web-desktop-consolidation/phase_10_machine_update.md).
The doorway installs nothing itself.
Its package ships an updater and the systemd units that run it (see "The machine's package" below): the doorway writes what a run is to do into a file, starts the unit, and reads what the updater then writes of itself.

An update is started on the agent side, by the agent that updates the workspace, and any agent of the machine may ask.
What protects the machine is what it will install: a release the repository's signed index lists, which is newer than the one it runs.
No client starts one, and the owner side serves the read alone.

The answer is the same wherever it is read: on the agent side, and as the owner's `update`.

```json
{
  "installed_version": "0.2.0",
  "activity": "IDLE",
  "last_run": {
    "target_version": "0.3.0",
    "from_version": "0.2.0",
    "channel": "stable",
    "started_at": "2026-11-30T09:00:00Z",
    "finished_at": "2026-11-30T09:01:10Z",
    "outcome": "ROLLED_BACK",
    "reason": "NOT_SERVING_AFTER_INSTALL",
    "is_way_back_kept": true,
    "log_tail": "..."
  }
}
```

- It is read from what the updater keeps in `DOORWAY_UPDATE_STATE_DIRECTORY`.
  `installed_version` is the doorway's own package version whatever the updater's `state.json` says.
  A machine that never ran an update answers `IDLE` and a null `last_run`, and so does one whose state file cannot be read as one, which the log says.
  A word the updater wrote that this build does not know is answered as it is.
- `activity` is `IDLE`, `DOWNLOADING`, `INSTALLING`, `VERIFYING`, `ROLLING_BACK` or `STALLED`.
  A run is under way exactly while the updater's mark of one, the file `unfinished`, is there and the state records no outcome of its last run.
  The updater records a run's outcome before it removes the mark, so a mark beside an outcome is one an updater did not live to remove, and the run reads as ended.
  A state that names a run with no mark reads `IDLE`.
  A run that is still unfinished ten minutes after it started reads `STALLED`, where a run the updater took up again, as after a boot, counts from when it wrote its mark again, and so does one the state names no start of.
- `last_run` is null on a machine that never ran an update.
  It holds the run's `target_version`, `from_version`, `channel`, `started_at` and `finished_at`, its `outcome` (`UPDATED`, `ROLLED_BACK` or `FAILED`, and null while it is under way), its `reason` (null, or `REPOSITORY_NOT_REACHED`, `REPOSITORY_REFUSED`, `VERSION_NOT_FOUND`, `NOT_NEWER`, `INSTALL_FAILED`, `NOT_SERVING_AFTER_INSTALL` or `NO_WAY_BACK`), whether the package to go back to was kept (`is_way_back_kept`), and `log_tail`, the last 8 KB of what the run printed.

The two requests of the agent side are answered by the doorway itself, ahead of the gateway's extension files, behind the gateway's password (`X-Latchkey-Gateway-Password`) as every agent route is.
The gateway also holds every request to its caller's policy before any route is looked for, so a machine's own policy starts with a permission for the two, `latchkey-self-machine-update`, which the doorway gives a policy that lacks it each time it starts (see "A machine's own policy" below).

- `GET /machine/update` answers the object above.
- `POST /machine/update` takes `{"channel", "version"}` and answers the object above, with the run under way.
  `channel` is one of `stable`, `beta` and `alpha`, and `version` a digit followed by at most 63 letters, digits, `.`, `+`, `~` and `-`.
  The doorway writes `request.env` into `DOORWAY_UPDATE_REQUEST_DIRECTORY`, runs `systemctl start --no-block imbue-doorway-update.service`, and answers the run as under way, which it goes on answering until the updater's state names the run, for two minutes at most.
  A start for the version a run is under way for answers the same and starts nothing, so it may be sent twice.
  One for another version is refused, with a status of 409, and one for the version installed answers the state and starts nothing, whatever run is under way.
  One for the version a stalled run was for starts the unit again, which is how such a run is taken up.
  Its `request.env` names the channel the run was started with, whichever one the start names: the updater carries on only the request a run was started with.
  One for another version than a stalled run's is refused as any other is, and starts the unit for the stalled run too, with that run's own request: a workspace's update sends no start for the version its machine runs, and a later release names another, so a start for the stalled run's own version need never come, and every later start would be refused.
  A stalled run whose state names no version, or no channel and version that fit the patterns a start is held to, is taken over by a start for any version: the updater reads such a state as no run, so there is none to carry on.

A refusal is the status and `{"error": "<a sentence>"}`, as the agent side's other routes answer one.

| Status | When |
|---|---|
| 400 | The body is not one JSON object of a `channel` and a `version` that fit their patterns. Nothing was written or started. |
| 401 | The request does not present the gateway's password. This one is the gateway's own, and also holds `"latchkeyError": true`. |
| 403 | The caller's policy does not allow the route, which is also what a doorway from before the route answers. The gateway's own, as above. |
| 409 | A run for another version is under way. |
| 413 | The body is over 64 KB. |
| 500 | `systemctl` could not be run, or systemd would not start the run's unit. |

A failure of a run is a state the read answers, and no refusal.
The start takes no turn among the operations that change what the machine holds.
The doorway of the user's computer answers neither request: an agent of a workspace there is refused by its policy (403), and a caller whose policy allows everything meets no route (404, with no body).

That `systemctl` command is the only process the doorway's own source starts.
It is run as a program with a fixed list of arguments and no shell, and nothing of a request is among them: the channel and the version reach the unit in its file, written only after each was held to its pattern, which systemd reads as the unit's environment.

A machine's doorway also writes the health line, to `DOORWAY_HEALTH_FILE`: its package's version, `SERVING` or `NOT_SERVING` for its agent listener, and the reason it is not serving or `-`.
It writes the line when its owner side is up and again whenever its agent listener's state changes, and removes it when it stops.
The updater reads it to learn that the doorway it installed came up.

**The machine group.**
`machine.web-access` and `machine.gateway-password` are sent by whoever sets a workspace up: a desktop that publishes or unpublishes it, and the connector that claims a machine for it.
They are served on the owner socket alone, and the signed listener never carries them.

- On a machine, `machine/web-access` takes `{"is_open", "host_id"}`, where `host_id` is the workspace's host, and refuses `owner_public_keys`.
  It keeps the two in `web_access.json` in the machine's latchkey directory, and binds or unbinds the signed listener.
- On the user's computer it takes `{"is_open", "owner_public_keys"}` for the host the `X-Doorway-Host` header names, with at least one key when `is_open`, and refuses `host_id`.
  It keeps them in `web_access.json` in that host's directory, and is served only by a doorway that was started with a signed listener.
- `machine/gateway-password` takes `{"password"}`, 32 to 256 characters of the base64 alphabet, and exists on a machine alone.
  A machine that holds no password stores it, as `apply-state` adopts one, and its gateway is built.
  A machine that holds that password changes nothing, and one that holds another refuses with `PASSWORD_ALREADY_SET`.

**Refusals.**
An operation that fails answers a status of 400 or above and one object.

```json
{ "code": "ACCOUNT_NOT_STORED", "error": "No credential is stored for that account.", "detail": null }
```

`code` is what a client acts on, `error` is a sentence for a log, and `detail` is what latchkey itself said, when it said anything.

| Status | Codes |
|---|---|
| 400 | `BAD_REQUEST` |
| 404 | `NOT_FOUND`, `UNKNOWN_SERVICE`, `UNKNOWN_REQUEST` |
| 409 | `ACCOUNT_NOT_STORED`, `SERVICE_EXISTS`, `SERVICE_IN_USE`, `POLICY_FORMAT_OLD`, `POLICY_FORMAT_NEWER`, `NOT_THIS_MACHINE`, `REQUEST_RESOLVED`, `PASSWORD_ALREADY_SET` |
| 422 | `CREDENTIALS_REFUSED`, `CREDENTIALS_UNUSABLE`, `LOGIN_MISMATCH`, `INVALID_DOMAIN`, `INVALID_ROUTE`, `BUNDLE_UNREADABLE`, `BROWSER_STATE_UNREADABLE` |
| 500 | `INTERNAL_ERROR` |
| 503 | `STORE_UNAVAILABLE` |

`SERVICE_EXISTS` also answers the registration the machine has, `LOGIN_MISMATCH` the OAuth endpoints the server publishes, and `REQUEST_RESOLVED` the verdict the request already has.
A policy that is not in the format this build writes is reported by the snapshot and never written.

### A machine's own policy

A machine's policy holds grants for third-party services alone, in format 2 of the policy, which `permissions-format-version` names.
Grants for a feature of one of the user's computers and for the Studio API, the grants that let a computer send a service's requests out, and the list of the workspace's agents are each computer's own.
The rule for the gateway's own routes holds the baseline permissions and two more.
`minds-api-proxy-forward-all` lets every agent call the routes the machine forwards to a computer: the computer decides.
`latchkey-self-machine-update` lets every agent read and start the update of the machine's doorway: what the machine will install decides.

No desktop sends a machine a policy, so a machine's doorway looks after it when it starts.

- A machine that has no policy is given the one every host starts from: the baseline in `src/data/agent_baseline_permissions.json`, as a machine holds it, with the schemas of the additional services.
- A policy the doorway finds is given what this build's baseline has and the policy lacks.
- A policy from before format 2 is migrated, once.
  What is a computer's own leaves it for `device_grants_before_split.json` beside it, as `{"rules": [...], "schemas": {...}}`, which the snapshot answers as `grants_before_split` and each computer takes its own part of.
  The stamp is written once the policy is, so a migration that stops anywhere is finished by the next start.
- Each copy of a request the machine kept for the desktops (`filed_permission_requests/v1/`) becomes a request the machine keeps itself, checked as a request is when it is filed, and one that does not pass is dropped.
  A copy that cannot be checked, because the machine's credential store cannot be opened, stays where it is, and every start tries the copies that are left.

A desktop build from before format 2 takes whatever policy `read-state` answers for the one its own gateway enforces, and a policy of format 2 would let the workspace's agents call every route of the Studio API on that desktop.
So `read-state` never answers a policy of format 2 or later.
It also answers none that holds the permission for every forwarded route under an older stamp, which is what a policy is when its stamp was not written after it was split.
Such a build keeps the policy it has, and the policy it then sends the machine is refused by `apply-state`.
A desktop of this build does not need the policy from that answer: it reads and changes such a machine's policy through its operations.

No desktop sends a machine latchkey's `config.json` either, so a machine's doorway also writes what this package keeps there when it starts: the built-in services it hides from agents, and the registrations of the additional services its catalog offers.
Everything else the file holds is kept.
The user's own computer migrates nothing: the policy it keeps for a workspace on it holds both kinds of grant, in the format Imbue Studio writes, and its `grants_before_split` is always null.

### Permission requests

An agent files a permission request with the doorway of the machine it runs on, and the doorway keeps it until its owner answers it.

**The agent side.**
On a machine the doorway answers four routes of them itself: `POST /permission-requests`, `DELETE /permission-requests/<request id>`, `GET /permissions/self` and `GET /permissions/available/<service>`.
It also answers `GET` and `POST /machine/update` (see "The update" above).
It serves nothing else under `/permission-requests` and `/permissions`, and forwards one request of it to a computer: a `GET /permissions/self` whose `X-Latchkey-Device` header names a computer, which that computer answers from the policy it keeps for the workspace.
That is how an agent reads what a computer shares with it, since no grant for a computer's own feature is in the machine's policy.
The routes under `/minds-api-proxy` and `/devices` are forwarded as before.

Filing checks the request as the gateway's `permission_requests` extension does, a `predefined` one against the machine's catalog, and answers 201 and the record it kept, whatever desktops are connected.
The doorway gives the request its id, and a body that names one is refused.
A request for a feature of a computer (`file-sharing`, `remote-execution`, `workspace`, `accounts`) is checked by its form alone, keeps the computers the `X-Latchkey-Device` header addressed it to (every one when it names none), and has nothing worked out of what approving it writes: that is the computer's to work out.
An agent that deletes a request withdraws it, and no verdict is recorded.

On the user's own computer the doorway answers the filing and the withdrawal of a workspace on that computer the same way, in full: it knows the computer's home directory and its device id.
A request a machine with no doorway forwards to it, and one Imbue Studio sends with its own credentials, is left as it is for the extension file.
The two are told apart by the policy the caller is held to: the host of a forwarded request has a machine of its own.

**The store.**
A pending request is one file, `permission_requests/v3/<request id>.json` in the latchkey directory, in the form the extension file keeps one, so the two read one directory.
A verdict is one file, `permission_requests/resolved/v1/<request id>.json`, kept for thirty days.

**The owner side.**
`requests/resolve` takes `{"request_id", "verdict": "GRANTED" | "DENIED", "grant"}`.
For a granted `predefined` or `custom-service` request, `grant` is what `policy/grant` takes, for the scope the request is for, and the doorway writes the policy, then the verdict, then removes the pending request.
For a denial, and for a granted request for a computer's feature, it records the verdict alone, and a `grant` is refused.
Resolving a request with the verdict it has succeeds, and with the other is `REQUEST_RESOLVED`.

**A grant for a number of requests.**
`requests/grant-limited` takes `{"request_id", "grant", "use_limit"}`, for a `predefined` or `custom-service` request alone.
`grant` is what `policy/grant` takes and is checked as it is, and `use_limit` is a whole number from 1 to 1000.
The request is given the verdict `GRANTED`, as `requests/resolve` gives it, and a request that has a verdict already is answered as there.
The policy's rules stay as they are.
The grant is kept in `limited_grants.json` beside the policy, as one entry: the request it answers, the scope, the account, the permissions that were chosen, the scope's implicit permissions, and the uses it has left.
A `proxy_device_id` sets the route as it does with any grant, and a host that has no policy file yet is given the one every host starts from.

The gateway looks at that file only for a request to a service that its caller's policy refused.
Such a request that one of a grant's chosen permissions covers, for the grant's account and within its scope, is let through and takes one of the grant's uses, and a grant with none left is removed.
One that the scope's implicit permissions cover is let through for as long as the grant has a use left, and takes none, whether or not a chosen permission covers it too: it is the handshake a client makes before it can ask for anything.
A use is taken when the request is let through, before it is sent, so a request the service then fails has taken one, and so has a dry run (`latchkey curl --dry-run`).
Two requests that arrive together cannot both take a grant's last use.
A file of grants that cannot be read lets nothing through, which the log says.
`policy/revoke` and `credentials/clear` remove an account's grants of this kind with its others.
The snapshot answers them apart from the policy's own grants, as `limited_grants`: each one's scope, account, chosen permissions and the uses it has left, in the order they were granted.
A file of them that cannot be read answers none there, which the log says.

Latchkey hands the doorway's check a request and the account it would be sent with, and not the policy its caller is held to.
So the doorway keeps the headers each request to the gateway arrived with for as long as it is handled, and reads the policy from the caller's token (`X-Latchkey-Gateway-Permissions-Override`), or takes the gateway's default for a caller with none.
It does not verify the token again: latchkey verifies it before it checks any permission, and answers a request whose token it cannot verify with a 401 and no check, which `tests/limitedGrants.test.ts` holds it to.
On the user's computer the policy has to be that of a local workspace's host, and on a machine the machine's own.

**Telling the desktops.**
When a request is filed, answered or withdrawn, a machine's doorway sends `POST /permission-requests/changed`, with no body, to each desktop that announced itself, over that desktop's tunnel and with the password and the token it announced.
It waits five seconds at most for each, and for none before it answers.
The doorway of the user's computer answers that route 204, and says so on `GET /doorway/v1/requests/follow` on its owner side: a response that stays open and carries one line of JSON, `{"host": "<host id>"}`, for each such word and for each change to a request of a workspace on that computer.
A stream with nothing to say carries a blank line every two seconds, and nothing is kept for a follower that is not there, so one that starts following reads every host once.

## The signed listener

A request from a web client's tab crosses the share relay and the workspace's container, which an agent controls.
So it is signed by the workspace's owner and encrypted to the doorway, and its answer is encrypted and signed in turn.
The design is [`specs/web-desktop-consolidation/phase_9_signed_path.md`](../../specs/web-desktop-consolidation/phase_9_signed_path.md), and what travels is in `src/signed/types.ts`, which the web client's sender holds the same shapes of.

**Two paths.**
The listener serves `GET /doorway/v1/signed/key` and `POST /doorway/v1/signed`, and answers a 404 for anything else.

- The first answers the doorway's encryption key, an X25519 key pair it makes when it starts and keeps in memory alone, with the doorway's clock.
- The second takes an envelope: one owner operation, its method and path included, padded to a fixed size and sealed to that key with HPKE (RFC 9180: DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, AES-256-GCM).
  The operation is handed to the code that serves the owner socket, and its status and answer come back inside an envelope only that request's sender can open, behind a status of 200.

**Padding.**
What an envelope holds is padded, a request and an answer alike, so that whoever carries it learns little from its size.
The padded form is 1 KiB, or that doubled as often as it takes, up to 64 KiB.
Above 64 KiB it is the next multiple of 64 KiB, where doubling would send up to twice what the envelope holds.
A request in any other padded form is refused as no envelope.

**Signatures.**
Every request is signed as [`docs/signature_profile.md`](docs/signature_profile.md) says, a strict profile of RFC 9421 and RFC 9530, and nothing of a request is acted on before it has passed the profile's verifier.
Every answer a client acts on is signed too, and bound to the signature of the request it answers.

| | On a machine | On the user's computer |
|---|---|---|
| The audience a request names | `vm:<host id>` of the one host `web_access.json` names | `vm:<host id>` of any local workspace's host, by the rules of `X-Doorway-Host` |
| The keys that may sign | Root's `authorized_keys`, read for each request | That host's `owner_public_keys`, read for each request |
| Answers are signed with | The key at `DOORWAY_ANSWER_KEY_PATH`, which the package's unit keeps in the machine's latchkey directory | The key at `DOORWAY_ANSWER_KEY_PATH`, which the caller names |
| The listener is bound | While `web_access.json` says the workspace has web access | For as long as the doorway runs |

Only a plain `ssh-ed25519` key may sign: a line with an option before the key type (`command=`, `restrict`, `from=`, `cert-authority`) does not count, and neither does any other key type.
A nonce is remembered, in memory, for as long as its request would be accepted again.

**What is carried.**
An inner request may name `status`, `snapshot`, `catalog`, the three `credentials` operations, the two `services` operations, the four `policy` operations, `requests`, `requests/resolve`, `requests/grant-limited`, the two `browser-state` operations and `update`, which is a read.
A doorway of the user's computer serves no `update`, and answers it as it answers any path it serves nothing at.
Any other path is answered a 404 inside the envelope: the documents, the `devices` operations, the machine group and `requests/follow` are never carried, and no path starts an update.
The two `browser-state` operations are answered a 404 by the doorway of the user's computer, which serves neither.

**Large bodies.**
The listener treats a request by the length its `Content-Length` states.

- At most 256 KiB, or no length: the body is read, to at most 256 KiB, and then every step of the profile is checked.
  That is what anyone who reaches the listener can have it hold.
- Above 256 KiB and at most 8 MiB: the listener first checks every step of the profile that needs no body, in the profile's order, and claims the request's nonce.
  Only then does it read the body, hold it to the digest the signed headers name, and open the envelope.
  So such a body is read only when the owner signed the request's headers, and the same headers sent again are refused as replayed with nothing of the second body read.
  A body that then fails its digest has used its nonce up.
- Above 8 MiB: `BODY_TOO_LARGE`, with nothing read.

One request above 256 KiB is handled at a time, from its body's first byte to its answer, and a second waits its turn with its body unread.
Only `browser-state.import` takes an inner body above 64 KB, so only it has a use for one.
An answer has no limit of the listener's.

**Refusals outside the envelope** are `{"code", "error", "detail"}` with the content type `application/vnd.imbue.doorway-refusal`, signed whenever the request carried a signature to bind them to.

| Status | Code | When |
|---|---|---|
| 401 | `SIGNATURE_REFUSED` | A step of the verifier failed. `detail` is `WRONG_AUDIENCE`, `UNKNOWN_KEY`, `MALFORMED`, `BAD_DIGEST`, `BAD_SIGNATURE` or `REPLAYED`. |
| 401 | `CLOCK_REFUSED` | The request was signed too far from the doorway's clock, which `now` answers. |
| 403 | `WEB_ACCESS_CLOSED` | On the user's computer, the workspace the audience names has no web access. |
| 409 | `KEY_UNKNOWN` | The envelope names a key the doorway does not hold. `key` answers the one it does. |
| 400 | `BAD_ENVELOPE` | The body is no envelope, or does not open to one operation. |
| 413 | `BODY_TOO_LARGE` | The body is over 8 MiB, or over 256 KiB in a request that does not state its length. |
| 404 | `NOT_FOUND` | The request is not one of the two routes: another path, another method, or a path with a query. |

**The answer key.**
In either role the key answers are signed with is the doorway's own: an Ed25519 key it creates at `DOORWAY_ANSWER_KEY_PATH` when it starts and finds no file there, in a file only its user reads.
A file that is there is never written over, whatever it holds: the record of a workspace with web access names the key in it.
The key is read for each answer, so one that is replaced on disk signs from the next answer on, and the status's `signed_listener.answer_key` reports its public half as an `ssh-ed25519` line.
A doorway whose answer key cannot be read, or could not be created, serves no signed listener, and its status says so.
A signed request that reaches a listener whose key has become unreadable since it was bound is answered an empty 503, which is unsigned, so no client acts on it, and nothing of the request is carried out.

## The extension files

`src/extensions/*.mjs` are the gateway's extension files, copied as they are from `libs/mngr_latchkey/imbue/mngr_latchkey/extensions/`.
A test there fails when a copy differs, for as long as both exist, so a change to one is made to both.

## The catalog files

`src/data/services.json`, `src/data/additional_services.json` and `src/data/workspace_permissions.json` are copies of the files `libs/mngr_latchkey` reads its catalog, its additional services and the verbs of the Studio API's routes over other workspaces from.
`src/data/service_plugins.json` names the services each pinned latchkey plugin adds, and `src/data/agent_baseline_permissions.json` holds the policy every host starts from.
The same test holds all five to what `libs/mngr_latchkey` has, so a change to one is made to both.

## The machine's package

The doorway reaches a machine as a Debian package, `imbue-doorway`, built for `amd64` and for `arm64`.
The package carries everything the doorway runs, so a machine downloads the package and nothing else, and what a machine runs is what the package's digest in a signed index stands for.
The design is [`specs/web-desktop-consolidation/phase_10_machine_update.md`](../../specs/web-desktop-consolidation/phase_10_machine_update.md).

```
/usr/lib/imbue-doorway/dist/                  the doorway's built JavaScript
/usr/lib/imbue-doorway/node/bin/node          Node.js, at the version package/pins.json names
/usr/lib/imbue-doorway/node_modules/          latchkey, the HPKE packages, and what they depend on, as pnpm-lock.yaml fixes them
/usr/lib/imbue-doorway/bin/                   the curl router, and the curl-impersonate it runs from beside itself
/usr/lib/imbue-doorway/plugins/<name>/        each latchkey plugin package/pins.json names, at its commit
/usr/lib/imbue-doorway/libexec/update         the updater
/usr/share/keyrings/imbue-doorway-archive-keyring.asc
/etc/systemd/system/                          the doorway's unit, the updater's two, and the firewall's
/etc/nftables.d/mngr-bridge-services.nft
/etc/ssh/sshd_config.d/mngr-latchkey.conf
```

The package's unit starts the doorway with the package's own Node.js, its signed listener on port 1990, root's `authorized_keys` and an answer key of the doorway's own, `doorway_answer_key` in the machine's latchkey directory.
The key is therefore kept wherever the machine's credential store is kept: removing or purging the package leaves the latchkey directory as it is.

The unit also holds the doorway to a share of the machine's memory.
The doorway runs outside the workspace's container, in the memory a machine keeps back from that container for everything else: 1024 MiB, or one sixteenth of the machine's memory where that is more, on a machine in the user's own AWS, GCP or Azure account.
Its gateway reads a request's body whole and hands it to the curl it sends the request with, which sends it on as it reads it, while a response is passed to its caller as it arrives and is held nowhere.

- `MemoryMax=384M` (with `MemorySwapMax=0`): past it the kernel kills the doorway in its own group, before the machine as a whole runs short, and systemd starts it again within seconds. The requests it was serving are lost, and nothing it keeps is: all of that is on disk.
- `OOMScoreAdjust=1000`: should the machine run out of memory all the same, the doorway is what the kernel kills first, ahead of the workspace's sandbox, which is the largest process there.
- `DOORWAY_MAX_BODY_SIZE_BYTES` is 64 MiB: the gateway answers a larger request body a 413, where reading it could have the doorway killed at the limit. A git push through the gateway whose packfile is larger therefore fails on a machine, and git reports it as `HTTP 413`. The first push of a workspace's whole history is such a push: the template's history alone packed to about 70 MiB in December 2026.

The numbers are measured, on a machine, with latchkey 3.33.2.
The doorway idles at about 40 MiB.
A request whose body arrives with a stated length costs it about one and a half times that body while it is handled: a 64 MiB one peaks near 135 MiB, and a 256 MiB one near 375 MiB.
One whose body arrives chunked, as a git push's does, costs it about twice the body, since the gateway holds the pieces and the body it joins them into at once: a 64 MiB one peaks near 170 MiB, a 128 MiB one near 300 MiB, and a 192 MiB one has the doorway killed.
What a request left behind is not all freed before the next one arrives: ten chunked 64 MiB bodies in a row peak between 170 and 300 MiB.
Two chunked 64 MiB bodies at once peak near 300 MiB, where two of 96 MiB have the doorway killed, which is why the limit is 64 MiB.
Three chunked 64 MiB bodies at once have it killed as well, and three of 48 MiB peak near 335 MiB.
A response costs it nothing that grows with its size: a download of 2 GB peaks near 85 MiB, and an event stream reaches its caller a line at a time.
A transfer that fails partway ends as a connection that is cut, never as a response that looks whole, and the curl of a caller that goes away is ended.
A download that is still under way when the doorway is stopped, as for an update, is cut once the ten seconds the doorway gives its requests are up.

The doorway of the user's computer has none of the three: the app starts it, and it reads request bodies of up to 512 MiB.
The package's firewall keeps both ports, 1989 and 1990, to the workspace's container and the machine's own processes: a packet for either that arrives on any interface but the docker bridge and loopback is dropped, and so is a new connection from the bridge to any other port of the machine.

Its `preinst` refuses the install over a policy in a format the package's doorway does not know: a stamp in `permissions-format-version`, in the machine's latchkey directory, that is later than the format the build knows.
A doorway installed over such a policy would answer it to a client as a policy of a format it knows.
The check is the package's own, so it holds for a first install, for an update, and for the reinstall of an earlier package.
It then removes the record of the version the doorway was last started under, so the `postinst` restarts the doorway over whatever was unpacked, and starts it without a restart only where nothing was.
Its `postinst` downloads nothing: it copies each plugin from the package into the latchkey directory when the copy there is at another commit, restarts the doorway, waits for its owner socket, and enables the unit that takes up an update a boot cut short.

### What a release may depend on

The package declares, as Debian dependencies, only what the doorway needs in order to run and Debian's stable release offers: `curl`, `ca-certificates` and `nftables` today (`DEBIAN_DEPENDENCIES` in `package/build.mjs`).
The installer and the updater have apt resolve those relations from the machine's own sources before the doorway is installed, so a release may add one, or need a newer version of one a machine holds.

| What a release needs | Where it goes |
|---|---|
| Something the doorway needs to run, which Debian's stable release offers | A dependency of the package, resolved by apt on the machine |
| Something the doorway needs to run, which Debian's stable release does not offer | Inside the package, as Node.js, latchkey and the curl programs are |
| Anything else on the machine that is to change with a release: Docker, containerd, gVisor, a unit | That release's own maintenance step: a unit the package ships and its `postinst` starts, which runs the new release's code |

The third row is not a dependency because the doorway runs on whatever a machine has of it.
The updater that carries an update out is the one already on the machine, which cannot know a later release's needs, while a package's own scripts are that release's code.
On an Imbue Cloud machine, Docker comes from a frozen snapshot of Docker's archive that holds one version, so a newer one can only come from such a step.

A relation never has an upper bound (`<<`, `<=`, `=`), which a test of the package holds it to: the previous package is put back over whatever a newer one had apt upgrade.

### Building it

```sh
pnpm run package                             # a development build for amd64
pnpm run package --arch amd64 --arch arm64   # one for each architecture
pnpm run package --release                   # the version in package.json, from committed files alone
pnpm run package --no-packages               # the installer and the manifest alone, which is what the app ships
```

`package/build.mjs` builds in two stages.
The first fetches what this project does not hold into `.package-cache/`, each thing held to its pin, so a second build fetches nothing.

| What | From | Held to |
|---|---|---|
| Node.js | The official Linux build, from `nodejs.org` | The SHA-256 `package/pins.json` names for the architecture |
| `node_modules` | `pnpm install --prod --frozen-lockfile`, for Linux, glibc and the architecture, with no symbolic links | The integrity hash `pnpm-lock.yaml` holds for each package |
| The two curl programs | The `latchkey-curl-shims` release | The SHA-256 `package/pins.json` names for the architecture |
| Each plugin | `git`, at the commit `package/pins.json` names | The commit's id, which is a digest of its content |

The second stage puts the package together from `dist/`, `package/tree/` and that directory, reaches no network, and writes the archive itself, so it runs wherever the app is built and gives the same bytes for the same inputs.
`--offline` runs the second stage alone, and fails on anything the cache lacks.
It refuses a compiled program of another architecture, and anything that is neither a file nor a directory.

**Versions.**
A release is the doorway's own version, `X.Y.Z`, and `--release` refuses a project directory with uncommitted changes.
Any other build is `X.Y.Z~dev.<time>.<hash>`: the time of the commit it was built from, in UTC, and a hash of what the package is made of.
dpkg sorts `~` before the end of a version, so every development build of `0.3.0` is older than `0.3.0`, and of two the later commit's is the newer.
Both architectures of one build have one version.
`SOURCE_DATE_EPOCH` takes the place of the commit's time where it is set.

**The version is held to what was released.**
`released-inputs.json`, beside `package.json`, records for each released version a digest of everything its release build read: the files `package/inputs.mjs` lists, for both architectures (`package/released-inputs.mjs`).
`tests/releasedInputs.test.ts` fails while `package.json` names a recorded version and this checkout's digest is another, with a sentence that says to raise `version`: the release pool never replaces a version, so a doorway that differs from a released one is another version.
A version with no record is not released yet, and a checkout that names one may hold anything.
So the first change to the doorway after a release raises the version, which releases nothing, and every later change rides on that number until the next release.
The release workflow prints the line that records a release (`node scripts/print-released-inputs.mjs`), and the pull request that promotes the release commits it (`apps/minds/docs/deploy/ops/app-release.md`, step 9c).
`tests/` is no input of a build, so a change to the tests alone needs no new version.

**What it writes** to `dist-package/`: `install.sh`, a `.deb` for each architecture that was asked for, and `manifest.json`.

```json
{
  "installer_filename": "install.sh",
  "machine_generation": 2,
  "known_policy_format": 2,
  "local_packages": {
    "amd64": {
      "filename": "imbue-doorway_0.3.0~dev.20261201T101500.4f2a9c1b77de_amd64.deb",
      "version": "0.3.0~dev.20261201T101500.4f2a9c1b77de"
    }
  }
}
```

### The installer

`install.sh` puts the doorway on a machine, from Imbue's package repository or from a package that was uploaded beside it.
It is sent as the text of one remote command, after lines that set five variables.

| Variable | What it is |
|---|---|
| `_dw_repository` | The repository the machine is to follow: `release` or `dev` |
| `_dw_channel` | The suite of it: `stable`, `beta` or `alpha` |
| `_dw_local_package` | The absolute path a package was uploaded to, or nothing |
| `_dw_local_package_version` | The version of that package, or nothing |
| `_dw_version` | The release, `X.Y.Z`, to install from the repository, or nothing for the newest version the suite lists |

It carries both repositories' public keys, from `package/keys/`, and refuses any other repository or channel, a version that is not a release, and a version beside an uploaded package.

1. It stops on a machine that is not marked generation 2, and on one whose policy is in a format later than the build knows.
   On a machine of a newer generation, or with a later policy, it prints `MNGR_LATCHKEY_OUTCOME=MACHINE_NEWER` and succeeds, so that whatever sent it leaves the machine alone.
2. It writes the repository's key, and the entry `/etc/apt/sources.list.d/imbue-doorway.sources` that names the repository, the channel and that key, each only where the machine holds none.
   A key that is there may be a later package's, and the channel an entry names is the one the machine's workspace last had it follow, so a run that names another repository or channel changes neither.
   The `release` key goes where the package ships it, and the `dev` key to `/etc/apt/keyrings/imbue-doorway-dev.asc`.
3. It keeps an entry it has just written only once apt has read the repository through it, and the index that was read is of the suite the entry names.
   An entry whose repository is not there, or whose index the key does not verify, fails every `apt-get update` of the machine, and one whose repository answers another suite's index is not one to update from, so the installer takes such an entry back, with the key when it wrote that too.
   A repository that could not be reached says nothing against the entry, which apt passes over in that state, and the entry stays.
   So it does where the read was ended before the repository answered.
   A machine left without an entry ends every update it is asked for as `FAILED` with `REPOSITORY_NOT_REACHED`, and is given the entry by the next run of the installer that can read the repository.
   The installer prints `MNGR_LATCHKEY_NOTE=REPOSITORY_NOT_FOLLOWED` when it takes an entry back, so that whatever sent it can say that the machine updates its doorway from nowhere.
4. With no uploaded package, it does nothing more on a machine that holds a doorway able to update itself, whatever version it was given: that doorway's version is its workspace's update to change.
   So it does on a machine whose updater is in the middle of a run, which holds the updater's lock: dpkg holds the package in part while that run installs, and an install beside it would replace what the run installs.
5. Otherwise it reads the repository's index and runs `apt-get install imbue-doorway`, or `apt-get install imbue-doorway=<version>` for the release it was given, or runs `apt-get install --allow-downgrades` on the uploaded package.
   It removes the uploaded package whether or not that install succeeds: each run is sent an upload of its own.
   The same command sent again, as after a connection that was lost, finds the upload gone: it does nothing more where the doorway the machine holds is of the uploaded package's version, which an earlier run installed, and fails, with nothing installed, beside any other version, which a failed install leaves.
   An install from the repository whose index cannot be read, for whatever reason, fails with nothing installed and nothing of the installer's left on the machine, and prints `MNGR_LATCHKEY_OUTCOME=REPOSITORY_NOT_READ`, so that whatever sent the installer can tell a repository that may be there later from an install that failed.
   An index of another suite than the entry names, or one that was read with no `InRelease`, is an index that cannot be read, and the line before the outcome names both suites.
   A release the index does not list fails the same way, before anything is purged or installed, and prints `MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED`: the bake asks the repository whether it lists the version before it sends the installer, so a hand-run installer is what meets this.
   The entry stays on the suite it was written with, whatever version was installed from it: a bake writes `alpha`, which lists every version any channel serves, and the workspace's first update rewrites the suite to its channel.
   What the doorway depends on comes from the sources the machine already has, whichever of the two the package comes from.
   The installer reads the relations the package declares (from the uploaded package, or from the index for the version it installs), reads the machine's own sources again, and has apt plan what it would do to satisfy them (`apt-get satisfy -s`): install what the machine lacks, and upgrade what is too old.
   A source of the machine that cannot be read does not stop the run, and apt resolves from the lists the machine holds.
   A plan that changes anything is printed and then carried out, before the doorway is installed, with dpkg told to keep a configuration file the machine changed.
   Where the machine's sources do not offer what the doorway depends on, or the plan would remove the machine's container runtime, its SSH server or its kernel, the run fails with nothing installed.
   The install from the repository then resolves the doorway from the index that was read and nothing else.
   Before it asks apt to install anything it runs `dpkg --configure -a`, since apt installs nothing over the journal of a dpkg that was ended in the middle of its work, as an earlier run whose connection was lost leaves it.
   A package that such a run left half unpacked is installed again (`--reinstall`), and is never purged, which dpkg refuses.
6. It prints `MNGR_LATCHKEY_OUTCOME=DONE`.

Each read of the repository names the doorway's entry as apt's only source, and reads into a lists directory of the doorway's own, `/var/lib/imbue-doorway/apt-lists`, which the installer makes for all to read, as apt's own is; apt makes the `partial` child it downloads into and gives it to its download user, so the read keeps apt's download sandbox.
So it neither waits for nor fails on any other repository of the machine, and touches none of the machine's lists; apt keeps that directory to what the read fetched, so it holds the one `InRelease` the suite check reads `Suite:` from.
Every apt that lists or installs the doorway's package is given the same entry and directory, with no cache kept of them, which would be a cache of the machine's packages without the rest of them.
apt waits for no lock on its lists, so the installer makes a read again, for at most two minutes, while another `apt-get update` holds the lock on the lists it reads, and does not take such a read for a repository that is not there.
Each read is ended after two minutes, so a source that does not answer costs the install that long and not all the time its sender waits for it.

### The updater

`/usr/lib/imbue-doorway/libexec/update` is the only thing on a machine that runs apt for the doorway.
The doorway installs nothing itself: it writes what is wanted to a file, starts a unit, and reads what came of it.
It is a POSIX shell script, and no second Node.js process, because the machine's memory is its scarcest resource.

| Unit | What it runs | What starts it |
|---|---|---|
| `imbue-doorway-update.service` | `update run`, with `request.env` | The doorway |
| `imbue-doorway-update-resume.service` | `update resume`, with the request `unfinished` holds | A boot at which `unfinished` exists |

Nothing of the package runs by the clock: a machine reads its repository only when it is asked for a version.

| Path | What it is |
|---|---|
| `/run/imbue-doorway-update/request.env` | `DOORWAY_UPDATE_CHANNEL=<channel>` and `DOORWAY_UPDATE_VERSION=<version>`, written by the doorway |
| `/var/lib/imbue-doorway/update/state.json` | What the last run came to, which the doorway reads: `installed_version`, `activity` and `last_run`, each always there |
| `/var/lib/imbue-doorway/update/unfinished` | The request of a run that has recorded no outcome |
| `/var/lib/imbue-doorway/update/previous.deb` | The package that was installed before the last run |
| `/var/lib/imbue-doorway/update/last.log` | What the last run printed |
| `/var/lib/imbue-doorway/update/dependency-packages` | The packages a run had apt fetch for the doorway to depend on, until the run ends and removes their downloads |
| `/var/lib/imbue-doorway/apt-lists/` | The doorway's own lists directory, readable by all as apt's own is, where apt reads the channel's index to and resolves the doorway's package from; the installer reads into it too |
| `/run/imbue-doorway/health` | One line the doorway writes: its package's version, `SERVING` or `NOT_SERVING`, and the reason or `-` |

**A run** has the sources entry name the channel it was given, reads that channel's index, and installs the version it was asked for, `apt-get install imbue-doorway=<version>`, after it has fetched the package of the version installed to `previous.deb` and downloaded that package.
The read gives apt the doorway's entry as its only source and the doorway's own lists directory, made where it is missing and left to apt to make its `partial` child in, so the read neither waits for nor fails on any other repository of the machine, touches none of its lists, and keeps apt's download sandbox.
apt keeps that directory to what the read fetched, so after a read that succeeded the run compares the `Suite:` of the one `InRelease` there with the suite the entry names: another suite, or no `InRelease`, ends the run as `FAILED` with `REPOSITORY_REFUSED` before anything is downloaded, and the log names both suites.
Every apt of the run that lists, downloads or installs the doorway's package is given the same entry and directory, with no cache kept of them, so it is resolved from the index that was checked.
What the version depends on is seen to before that package is downloaded, from the machine's own sources: apt resolves what a package depends on before it downloads it, and the doorway's index offers nothing else.
The run reads the relations the index names for the version, reads the machine's own sources again, and has apt plan what it would do to satisfy them (`apt-get satisfy -s`), which the log then holds: install what the machine lacks, and upgrade what is too old.
A read of the machine's sources is ended after two minutes, and is made again, for as long as apt would wait for dpkg's lock, only while another apt holds the lock on the machine's lists.
A source of the machine that cannot be read does not stop the run, and apt resolves from the lists the machine holds.
A plan that changes nothing is the usual one, and asks nothing more of apt.
One that changes something is downloaded, for at most two minutes, and carried out, and what it downloaded is removed when the run ends.
dpkg has nobody to ask what to do with a configuration file the machine changed, so it is told to keep such a file and to take the package's own where the machine changed nothing.
It then waits for at most sixty seconds for a health line that names the new version, and that says `SERVING` when the doorway was serving agents before.
On that line it ends as `UPDATED`.
When the install fails part of the way, or the line does not come, it installs `previous.deb` again and ends as `ROLLED_BACK`.
That install is given no source but the file, so it reads no repository.
apt also fails when another package of the machine cannot be configured, so what decides after an install apt reports as failed is the state dpkg holds the doorway's package in: one that is installed whole at the version asked for is waited for as any other.
It ends as `FAILED`, having changed nothing, for a repository it cannot read (`REPOSITORY_NOT_REACHED`, or `REPOSITORY_REFUSED` for an index apt would not accept or one of another suite than the entry names), a version the index does not hold (`VERSION_NOT_FOUND`), and one that is not newer than the one installed (`NOT_NEWER`).
It ends as `FAILED` with `INSTALL_FAILED`, with the doorway as it was, when the index does not say what the version depends on, when the machine's sources do not offer it, when apt's plan for it would remove the machine's container runtime, its SSH server or its kernel, when what it depends on cannot be downloaded or installed, when the doorway's package cannot be downloaded, and when the install of the doorway fails before it unpacks anything.
The last three of those may leave a package the doorway depends on installed or upgraded, which is why no reason says anything of the machine's other packages.
A package of the doorway that apt could not fetch, or would not accept, ends the run with `REPOSITORY_NOT_REACHED` or `REPOSITORY_REFUSED` in place of `INSTALL_FAILED`, as an index does.
A version dpkg holds in part, whose install it could not finish, is not one the machine runs: a run that is asked for that version or an earlier one ends with `INSTALL_FAILED`, since a workspace's update goes on past `NOT_NEWER`.
So it does when the package of the version installed is one the index lists and it could not be fetched to `previous.deb`: only a version the index does not list, as a developer's build is, is updated from with no way back.
It ends as `FAILED` with `NO_WAY_BACK` when there is no previous package, when the previous package refuses the policy the new doorway left, and when the previous doorway does not come up either.

Each step leaves the machine as it was when it is repeated, so a run that was cut short is taken up by running it again: the resume unit does at the next boot, and so does a start of the same request.
A run that was cut while it put the previous package back goes on putting it back.
A run that was cut after it recorded its outcome and before it removed `unfinished` has ended: `update resume` removes the file and runs nothing, and a start of the same request by the doorway, which answers that run as ended, is a new run.
What a run is taken up from (its request, its state, the previous package, and whether the doorway was serving) is flushed to the disk as it is written, so a loss of power leaves none of it empty.
The updater runs from a copy of itself under `/run`, since the install it starts replaces the file it was started from.
The updater takes one lock, so a second start of a run does nothing while one is under way.
apt waits for dpkg's lock for two minutes, so a run that meets the machine's own unattended upgrade waits for it.
apt waits for no lock on its lists, so a run reads the index again, for as long, while another `apt-get update` holds the lock on the lists it reads.
A run that ends removes the doorway's packages from apt's archive directory (`/var/cache/apt/archives`), where apt would otherwise keep each one it downloaded for good, and the installer does the same after its install.

A run's waits come to less in all than ten minutes, which is how long the workspace's update waits for a run and when the doorway calls one stalled.
The times below count from when the updater starts, for a run that is taken up again as for a new one.

- A run has five minutes to have everything ready for the doorway's own install: its index read, the previous package kept, what the doorway depends on installed, and the doorway's package downloaded.
  Each read and download is ended when that time is up, a wait for a lock ends with it, and a read or download that would start after it is not made.
  The run then ends as `FAILED` with the doorway as it was: with `REPOSITORY_NOT_REACHED` where the doorway's index or one of its packages was being fetched, and with `INSTALL_FAILED` otherwise.
- The install of the doorway waits for dpkg's lock until seven minutes after the start at the latest.
- A doorway is given sixty seconds to come up, and the install that puts the previous package back waits for the lock for thirty seconds at the least, however late it comes.

What dpkg itself takes to install a package is held to nothing, since an install that is ended part of the way leaves a package half installed.
The updater's unit ends a run that hangs after thirty minutes.

## Latchkey

The doorway uses two things latchkey exports for a program that embeds it: `createEmbeddedGateway`, which builds the gateway as a request handler for the doorway's own server, and `runCli`, which runs a `latchkey` command inside the doorway's process.
`package.json` names the latchkey it is built and tested against, at an exact version, and `pnpm-lock.yaml` fixes that release and everything it depends on.
A machine runs the same one: the package carries the `node_modules` the lockfile installs, so no second pin names a latchkey for a machine, and `package/pins.json` holds none.
`libs/mngr_latchkey/imbue/mngr_latchkey/doorway_alignment_test.py` holds the version in `package.json` equal to the one the gateway's package installs on a machine of generation 1 (`LATCHKEY_VERSION`), and `apps/minds/imbue/minds/test_latchkey_version_alignment.py` holds it equal to the one the app ships.

## Development

```sh
just test-doorway        # from the repository root: install, type-check, build, test
```

or, in this directory:

```sh
pnpm install --frozen-lockfile
pnpm run typecheck
pnpm run build
pnpm test
pnpm run package
```

`pnpm run build` writes the build to `dist.next/` and moves it into `dist/` whole once it is complete, so that a doorway run out of this checkout (a dev launch of the app runs `bin/doorway.mjs`) is never left without a build while one is made.
A doorway that is running keeps the code it loaded, and the next one started runs the new build.
`node scripts/build-package.mjs` runs the build and the package build one after the other, and records beside the package a digest of everything they read (`dist-package/inputs.sha256`, `package/inputs.mjs`).
With `--if-stale` it builds nothing when that digest is still the checkout's, which is how the pool bake's recipes ask for the package.
With `--no-packages` it builds the installer alone, with no package beside it and no build of the doorway, which is what those recipes ask for on a tier that follows the release repository, where the bake installs a released version and refuses a directory that holds a package (`just doorway-package --no-packages` runs it so by hand).
With `--no-packages --with-program` it builds the doorway beside the installer alone, which is what a start of Imbue Studio from a checkout asks for against an env that follows the release repository: this computer runs the checkout's doorway, and its machines install a released one.
A build that builds the doorway records what it read in the built doorway too (`dist/inputs.sha256`), and with `--if-stale` the doorway is built again only once that has moved, whatever was built of the installer since.
`pnpm run package` on its own removes the digest recorded beside the package it writes over, so `--if-stale` builds after it.

`tests/vectors/` holds the documents and answers that this project and the Python that sends them are both held to, and `tests/vectors/operations/` the cases the owner's operations and the desktop's own handlers of them are both held to.
`tests/vectors/signing/` holds the cases of the signed path, which the web client's sender is held to as well: the signature profile's own, and the envelope's and its padding's, of which `UPDATE_SIGNING_VECTORS=1 pnpm test` writes the envelope's from their inputs.
