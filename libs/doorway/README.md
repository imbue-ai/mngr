# doorway

The doorway is the one service on a workspace's machine.
It runs the [latchkey](https://github.com/imbue-ai/latchkey) gateway inside its own process, and takes the place of the `latchkey gateway` process, its extension files and the shell commands a desktop drives a machine through.

The design is [`specs/web-desktop-consolidation/phase_7_the_doorway.md`](../../specs/web-desktop-consolidation/phase_7_the_doorway.md), and the plan it is a step of is [`specs/web-desktop-consolidation/spec.md`](../../specs/web-desktop-consolidation/spec.md).

This is a TypeScript project with no Python in it.
It runs on Node.js 20 or newer.
Its runtime dependencies are latchkey and three packages of the `hpke-js` family (`@hpke/core`, `@hpke/dhkem-x25519` and `@hpke/common`), each pinned to one exact version, which encrypt what travels on the signed listener.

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
| The agent routes it answers itself, ahead of those files | Filing and withdrawing a request of a workspace on this computer, and a machine's word that its requests changed | Filing and withdrawing a request, and reading the caller's policy and what a service offers |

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
| `DOORWAY_HOST_KEY_PATH` | The file of the SSH host key answers are signed with |

## The owner side

`GET /doorway/v1/status` answers what the doorway is and whether it is serving:

```json
{
  "doorway_version": "0.1.0",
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
| `snapshot` | `GET snapshot` | Answers what the machine holds: its stored accounts, its grants, the permissions of a computer's own features, each service's route, the format of its policy, and what its policy held for the user's computers before those grants left it. It holds no credential. |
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
| `browser-state.export` | `POST browser-state/export` | Hands the machine's browser state out, encrypted under a key made for one sign-in, when the machine's owner chose to keep one. It answers that choice too, and changes nothing. |
| `browser-state.import` | `POST browser-state/import` | Takes a browser state back in place of the one the machine held, or removes the one it held, and records which of the two its owner chose. |
| `devices.announce` | `POST devices/announce` | Records one of the user's desktops as connected to the machine. |
| `devices` | `GET devices` | Answers each known desktop, and none of its secrets. |
| `machine.web-access` | `POST machine/web-access` | Says whether the workspace has web access, which is what opens and closes the signed listener for it. Answers `{"signed_listener": ...}` as the status holds it. |
| `machine.gateway-password` | `POST machine/gateway-password` | Gives a machine that holds none its gateway's password, and has the gateway built. Answers `{"agent_listener": ...}` as the status holds it. |

A read answers its own shape, and so does `browser-state.export`.
Every other operation but the two of the machine group answers `{"snapshot": ...}` as the machine stands afterwards, `services.register` also the name the service was registered under, `requests.resolve` also the verdict, and `browser-state.import` also the choice it recorded.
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
The rule for the gateway's own routes holds the baseline permissions and one more, `minds-api-proxy-forward-all`, which lets every agent call the routes the machine forwards to a computer: the computer decides.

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

No desktop sends a machine latchkey's `config.json` either, so a machine's doorway also writes what this package keeps there when it starts: the built-in service it hides from agents, and the registrations of the additional services its catalog offers.
Everything else the file holds is kept.
The user's own computer migrates nothing: the policy it keeps for a workspace on it holds both kinds of grant, in the format Imbue Studio writes, and its `grants_before_split` is always null.

### Permission requests

An agent files a permission request with the doorway of the machine it runs on, and the doorway keeps it until its owner answers it.

**The agent side.**
On a machine the doorway answers four routes itself: `POST /permission-requests`, `DELETE /permission-requests/<request id>`, `GET /permissions/self` and `GET /permissions/available/<service>`.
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
Every answer is signed too, and bound to the signature of the request it answers.

| | On a machine | On the user's computer |
|---|---|---|
| The audience a request names | `vm:<host id>` of the one host `web_access.json` names | `vm:<host id>` of any local workspace's host, by the rules of `X-Doorway-Host` |
| The keys that may sign | Root's `authorized_keys`, read for each request | That host's `owner_public_keys`, read for each request |
| Answers are signed with | The machine's SSH host key, read for each answer | The key at `DOORWAY_ANSWER_KEY_PATH` |
| The listener is bound | While `web_access.json` says the workspace has web access | For as long as the doorway runs |

Only a plain `ssh-ed25519` key may sign: a line with an option before the key type (`command=`, `restrict`, `from=`, `cert-authority`) does not count, and neither does any other key type.
A nonce is remembered, in memory, for as long as its request would be accepted again.

**What is carried.**
An inner request may name `status`, `snapshot`, `catalog`, the three `credentials` operations, the two `services` operations, the four `policy` operations, `requests`, `requests/resolve` and the two `browser-state` operations.
Any other path is answered a 404 inside the envelope: the documents, the `devices` operations, the machine group and `requests/follow` are never carried.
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
| 404 | `NOT_FOUND` | The path is neither of the two. |

A doorway whose answer key cannot be read serves no signed listener, and its status says so.

## The extension files

`src/extensions/*.mjs` are the gateway's extension files, copied as they are from `libs/mngr_latchkey/imbue/mngr_latchkey/extensions/`.
A test there fails when a copy differs, for as long as both exist, so a change to one is made to both.

## The catalog files

`src/data/services.json`, `src/data/additional_services.json` and `src/data/workspace_permissions.json` are copies of the files `libs/mngr_latchkey` reads its catalog, its additional services and the verbs of the Studio API's routes over other workspaces from.
`src/data/service_plugins.json` names the services each pinned latchkey plugin adds, and `src/data/agent_baseline_permissions.json` holds the policy every host starts from.
The same test holds all five to what `libs/mngr_latchkey` has, so a change to one is made to both.

## The machine's package

`pnpm package` writes three files to `dist-package/`: `imbue-doorway_<version>_all.deb`, the `bootstrap.sh` that installs it and what it depends on, and a `manifest.json` that names both.
The archive is written by `package/build.mjs` itself, so the build runs wherever the app is built.
What the package has a machine download, and at which versions, is in `package/pins.json`, but for the three HPKE packages, whose versions the build reads from `package.json`.
The install names all three at their exact versions beside latchkey: it runs with no lockfile, so a package left unnamed would come at whatever version the others allow.

The package's unit starts the doorway with its signed listener on port 1990, root's `authorized_keys` and the machine's Ed25519 SSH host key.
Its firewall keeps both ports, 1989 and 1990, on the docker bridge: a packet for either that arrives on another interface is dropped, and so is a new connection from the bridge to any other port of the machine.

`bootstrap.sh` installs only on a machine marked as generation 2, and never over a policy in a format the package's doorway does not know.
Before it installs anything it reads the stamp of the policy's format, `permissions-format-version` in the machine's latchkey directory.
On a stamp later than the format the build knows (`known_policy_format` in the manifest), it removes the uploaded package and answers as it does on a machine of a newer generation, so the desktop that sent it leaves the machine alone.
A doorway installed over such a policy would answer it to a desktop as a policy of a format it knows.
A machine with no stamp holds a policy from before stamps, and a stamp that is not a whole number fails the script.

## Latchkey

The doorway uses two things latchkey exports for a program that embeds it: `createEmbeddedGateway`, which builds the gateway as a request handler for the doorway's own server, and `runCli`, which runs a `latchkey` command inside the doorway's process.
`package.json` names the latchkey it is built and tested against, and `package/pins.json` the one a machine installs; a test holds the two equal.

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

`tests/vectors/` holds the documents and answers that this project and the Python that sends them are both held to, and `tests/vectors/operations/` the cases the owner's operations and the desktop's own handlers of them are both held to.
`tests/vectors/signing/` holds the cases of the signed path, which the web client's sender is held to as well: the signature profile's own, and the envelope's and its padding's, of which `UPDATE_SIGNING_VECTORS=1 pnpm test` writes the envelope's from their inputs.
