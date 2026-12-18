# Latchkey permissions

Imbue Studio's agents access third-party services (Slack, GitHub, Google Drive,
...) through [Latchkey](https://github.com/imbue-ai/latchkey). This page
describes how the desktop client surfaces permission decisions to the user
and how the agent receives the answer.

Every workspace sees exactly one gateway at one fixed URL, decided when the
workspace is created. Local workspaces use the desktop-resident gateway,
reverse-tunneled onto their own loopback (`http://127.0.0.1:1989`). Remote
workspaces use the VPS-resident gateway for third-party calls, reached over the
container's docker bridge as `http://host.docker.internal:1989` (an nftables
policy on the VPS keeps that port reachable from the bridge and the VPS's own
loopback only, and the bridge from reaching anything else on the VPS); its
bundled forwarding extension proxies `/permissions`, `/permission-requests`, and
`/minds-api-proxy` requests back to a desktop gateway over that desktop's own
SSH tunnel (see [Desktops](#desktops) for how a request picks one when the
user has several). (An existing
remote workspace whose container predates the `host.docker.internal` mapping
was pointed at `http://127.0.0.1:1989` when it was created and reaches the same
VPS-resident gateway over a reverse SSH tunnel instead.) This keeps the permission queue,
permissions files, and the Imbue Studio API on the user's computer without requiring a
second gateway URL or a different agent skill.

## End-to-end flow

1. **Agent makes a call.** The agent issues an HTTP request to the
   `latchkey gateway` Imbue Studio manages for the workspace (or to `latchkey curl`
   directly). The agent's environment carries the gateway URL, a shared
   password (sent in `X-Latchkey-Gateway-Password`) and a permissions
   override JWT (sent in `X-Latchkey-Gateway-Permissions-Override`) that
   points the gateway at the agent's own permissions file.
2. **Gateway responds with success, no-credentials, or not-permitted.**
   * 200: success, nothing to do.
   * 400 with `Error: No credentials found for <service>` (or `... are expired`):
     the user has not yet authenticated to the service.
   * 403 with `Error: Request not permitted by the user.`: the user has
     authenticated but has not allowed this kind of request.
3. **Agent files a request with the gateway.** On any of the blocked
   outcomes, the agent POSTs to the gateway's `/permission-requests`
   extension with the request type, its type-specific payload, and a
   one-paragraph rationale, then ends its turn and goes idle. The gateway
   persists the request in its own queue.
4. **The user opens the request.** The gateway's own persisted queue is
   the pending set: the desktop client reads it on demand (minus requests
   with a recorded verdict) and follows the gateway's stream only as a
   change signal. A pending request never opens anything by itself: it
   waits behind the chat card's "Review & respond" relay and the "Waiting
   on you" rows in a workspace's Permissions tab.
   Either one opens the permission popup as a **centered dialog** over the
   current window, on a dim backdrop. The popup is the only review
   surface; the other ways in all lead back to it: the titlebar bell's
   notification feed (whose pending rows carry the request), its toast
   cards, and OS-notification clicks each jump to the asking workspace and
   open the same popup there. It floats over whatever is on screen,
   including Settings, so dismissing it via Approve/Deny, the close button, a backdrop
   click, or Escape returns the user to their work with nothing changed
   underneath.

   The popup shows one request at a time, headed by a "Permission request
   for [dot] <workspace>" eyebrow. Resolving it advances to the next
   pending request, and the popup dismisses itself when none remain; a
   request resolved on another surface advances the popup the same way.

   The page renders a single-scope permission dialog:
   * The dialog header is the service's brand mark in a rounded square
     followed by the service name plainly (no monospace pill). The asking
     workspace is named once, in the popup's own "Permission request for
     <workspace>" eyebrow, so the dialog does not repeat it. Below the
     header sit the **Account** section (whenever anything is signed in,
     see below) and then the agent's rationale under a **Reason** heading.
   * By default the dialog shows a **simple, informative view**: a single
     summary heading ("Approving will let the agent") above a read-only
     list of what will be granted on Approve -- each permission in plain
     English, never its schema name -- plus only the Approve / Deny
     buttons. This keeps the common case approachable for non-technical
     users.
   * A small **"Adjust"** link, below the permission list and indented to
     its text column, reveals the full **editor view**, which exposes a
     switch per [Detent](https://github.com/imbue-ai/detent)
     permission schema available for that scope, grouped by the area it
     acts on. The available schemas are the scope's permissions in the
     machine's catalog (`GET catalog`), which the page keeps for as long as
     the snapshot names the same version of it. The selection lives in
     the dialog rather than in the markup, so the two views are the same
     set seen two ways and the simple view's Approve submits whatever the
     editor was left holding. A **"Back to agent's picks"** link above the
     editor returns to the summary and restores exactly the set the
     request arrived with, discarding whatever was changed in the editor.
   * The detent ``any`` schema (matches every request inside the scope)
     is **Everything (unrestricted)**, the first switch of the leading
     **Full access** group, in the warning tone. It is **not** selected
     by default, and so never appears in the simple view's read-only
     list. While it is on, every other switch reads as on too, and only
     the catch-all is submitted. Turning it off brings back the
     selection from before it. Turning one of the other switches off
     while it is on turns the catch-all off and leaves every other
     permission selected.
   * The dialog preselects (and the simple view lists) the union of (a)
     permissions already granted for that scope on the agent's host and
     (b) the permissions the agent declared in the request event.
     Approving without changes grants exactly that union; opening the
     editor and turning more on broadens it, turning them off narrows or
     revokes. The editor therefore doubles as a revocation UI.
   * The Approve button stays disabled while nothing is selected, so if
     the agent submitted an empty ``permissions`` tuple and the user has
     no prior grants for the scope, the simple view shows a prompt to use
     "Adjust" and the user must actively pick something there before
     approving.
6. **User approves.** Approving a request for a third-party service is a
   sequence of [owner operations](#the-owners-operations) the front end sends
   for the asking workspace's machine. Each step does no harm when it is sent
   twice, so a step that fails leaves the request **pending** with the reason
   in the dialog, and approving again starts over from the step that failed.
   A failed approval is never recorded as a denial.
   1. For a `custom-service` request, `services/register` registers the
      service (see
      [Creating a connection an agent asks for](#creating-a-connection-an-agent-asks-for)).
   2. When the selected account has no credential that works, the account is
      connected: by `credentials.signIn`, which runs latchkey's browser
      sign-in on this computer (see
      [Signing in](#signing-in)), or by `credentials/add` with the values the
      user typed into the dialog's form (see
      [Manual credential entry](#manual-credential-entry)). Whether an account
      works is what `credentials/check` answers: the dialog is drawn at once
      from the snapshot and the catalog, and the check runs beside it. Approve
      waits for its answer while a stored account is selected, so an account
      the check finds does not work is connected before the grant is written;
      a new account, which the check says nothing of, is not held.

   Steps 3 to 5 are those of a machine that does not keep its own requests;
   what a machine that keeps them does in their place follows them.

   3. `policy/grant` sets what the account may do within the scope. The
      machine's policy then holds the rule, the schema that gates it on the
      account and, for a scope the permission library does not define, the
      scope's own definition; a scope's handshake permissions are added to
      what was chosen.
   4. `policy.route` puts this computer first on the service's route, when
      the agent asked for a proxy and the user left it on (see
      [An agent asking for a proxy](#an-agent-asking-for-a-proxy)).
   5. `requests.resolve` records the verdict with the notice the front end
      worded for the agent. The backend drops the request from this
      computer's queue, appends a `GRANTED` response event to
      `~/.minds/events/requests/events.jsonl`, has the machine withdraw the
      request from the user's other computers, and sends the request's chat
      the notice (it ends with the request's id and the verdict, so the chat
      harness can pair it with the right card); the agent wakes up and decides
      whether to retry. The notice goes through the workspace's chat app, so a
      chat that has moved to a new agent still hears it; an `mngr message` run
      inside the workspace is the backoff for one whose template has no
      chat-messaging script. Delivery is retried with backoff for as long as
      the app runs, so a notice for a stopped workspace lands when that
      workspace next comes up; the in-chat card does not depend on it (see
      step 8).

   For a request its machine keeps (see
   [A machine that keeps its own policy and requests](#a-machine-that-keeps-its-own-policy-and-requests))
   the front end sends no `policy/grant` and no `policy.route`. When the
   proxy is left on, this computer first agrees to send the service's
   requests out (its own `device-grants/route-agreement`). Then one
   `requests/resolve` on the machine's doorway carries the verdict with the
   `grant` to write, which names this computer as `proxy_device_id` when the
   proxy is left on. The machine sets the route and writes the grant, then
   records the verdict and drops the request, and the front end sends the
   notice to the request's chat through the workspace's chat app, once.

   A request for a computer's own feature (`file-sharing`,
   `remote-execution`, `workspace`, `accounts`) is granted by
   `POST /requests/<id>/grant`, whose handler writes the grant, records the
   verdict and sends the notice itself.
   **Allow once.** The dialog of a request for a predefined service has a
   third, quieter answer beside Deny and Approve: **Allow once** ("Sign in &
   allow once" where Approve would sign in). It runs the same steps as
   Approve, with whatever the dialog has selected, and differs in the last
   one: the front end sends the machine's doorway `requests/grant-limited`
   with a `use_limit` of 1 in place of `requests/resolve`. The machine gives
   the request the verdict `GRANTED` and keeps the grant beside its policy
   (`limited_grants.json`), which it does not change. The grant lets one
   request through that the policy would have refused and is then removed,
   so the next one is refused and the agent asks again. A request the
   standing permissions already allow takes nothing from it, and neither
   does the handshake a scope's implicit permissions cover. The one use is
   taken when the request is let through: a request the service then fails
   has taken it, and so has a dry run, which the notice tells the agent.
   Signing in, a registered proxy route and the account's credentials stay,
   as after any approval.

   The workspace's Permissions tab shows a grant that has not been used as
   a badge beside the switch of the permission it is for, while that switch
   is off: "Allowed once" (or "Allowed N more times" where several such
   grants add up). The badge sits in the column of switches because that is
   the column read for what is allowed, and a switch that is off would
   otherwise say that nothing is; pointing at it says that the next request
   goes through although the switch is off. It is read from the snapshot's
   `limited_grants`, so it is as current as the tab's last read of the
   machine. A permission whose switch is on shows none, since the standing
   permission already covers it. Revoking the
   account's access there, or signing it out, removes a grant that was not
   used.

   The answer is offered only where the machine keeps its own requests and
   its doorway names `requests.grant-limited`: a machine that runs no
   doorway, one from before the operation, and a request to create a
   connection get Deny and Approve alone. How the doorway counts is in
   `libs/doorway/README.md` ("A grant for a number of requests").
7. **User denies.** For a third-party request the front end sends
   `requests.resolve` alone, with the verdict `DENIED` and its notice; for a
   request for a computer's own feature, `POST /requests/<id>/deny`. Either
   appends a `DENIED` response event and sends the request's chat the notice
   by the same route as a grant's. `latchkey_permissions.json` is not touched.
8. **The asking workspace hears the verdict at once.** Either resolution
   also sends the workspace a one-entry `minds:permission-resolutions`
   embed contract message (see `docs/embed-contract.md`), so its in-chat
   card flips to Approved/Denied without waiting for the agent's own
   resolution message to travel back through the transcript. It goes only
   to the workspace that asked, and only when that workspace is the one on
   screen -- the chrome mounts one workspace frame at a time, so no other
   workspace has a live page to update. A workspace page built AFTER the
   verdict (a reload, or returning to a workspace resolved while another
   was displayed) is covered by the snapshot: whenever the chrome (re)loads
   a frame it pushes that workspace's recent verdicts, read from the
   response event log via `/ui/api/inbox/resolutions`. Once the
   transcript's own classified resolution lands, it takes over.

## The owner's operations

Everything a page reads or changes about a machine's connections is one of the
owner's operations, defined in
`specs/web-desktop-consolidation/phase_8_owner_operations.md` and, as they
travel, in `libs/doorway/src/operations/types.ts`. A machine that runs a
doorway carries them out itself, under `/doorway/v1/`, reached through the
machine pass-through. For a machine that runs none, and for this computer when
its doorway setting is off, the backend answers the same request at
`/ui/api/workspaces/<workspace id>/machine/<operation path>` with the same
shape, codes and statuses, by the path the desktop has: this computer's own
store and the host's policy file for a workspace on this computer, and this
computer's copy of the machine with a push for a remote one (see
[Per-machine credentials](#per-machine-credentials)). The front end's machine
client chooses between the two from the operations the machine's status names.

| Operation | What it does |
|---|---|
| `GET snapshot` | What the machine holds, without any credential: its stored accounts, its grants for third-party services, the ones among them that hold for a number of requests, the permissions for a computer's own features and for the Studio API, each service's route, and whether its policy is in the format this build writes |
| `GET catalog` | What the machine's latchkey supports: each service's scopes and permissions, how an account of it is connected, and the registration of a service the machine registered itself |
| `POST credentials/add` | Stores typed values as one account of one service, and checks that it works |
| `POST credentials/clear` | Signs one account out, removes its grants, and removes a registered service with its last account |
| `POST credentials/check` | Asks latchkey, over the network, whether each stored account of one service still works |
| `POST services/register`, `services/remove` | Registers a service the catalog does not ship, and removes one no account is stored for |
| `POST policy/grant`, `policy/toggle`, `policy/revoke` | Sets what one account may do within one scope, turns one permission on or off, and removes every grant of one account of one service. Revoking, and turning a permission off, find the rules by their structure, so a grant whose service the catalog no longer lists can still be removed |

A doorway of a machine that keeps its own requests serves more:
`POST policy/route` (where one service's requests leave from), which the
backend answers too, for a machine whose doorway does not name it (the table
of the backend's own routes below); `GET requests`,
`POST requests/resolve` and `POST requests/grant-limited` (a grant that
holds for a number of requests, which "Allow once" sends), which have no
twin in the backend (see
[A machine that keeps its own policy and requests](#a-machine-that-keeps-its-own-policy-and-requests)); and on a machine
`POST devices/announce`, which `mngr latchkey forward` calls, and
`GET devices`. A machine's own doorway also serves
`POST browser-state/export` and `POST browser-state/import`, which hand the
browser a sign-in from the web left on the machine out to the next one and
take it back (see `libs/doorway/README.md`); they have no twin in the
backend, the doorway of this computer serves neither, and no desktop sends
them. A doorway with a signed listener also serves
`POST machine/web-access`, which the backend's publish, unpublish and sync
send and no page does (see
[The signed listener and web access](#the-signed-listener-and-web-access)).

The backend holds no logic about what a page shows: it answers the snapshot
and the catalog (`latchkey/machine_state.py`), and the front end builds the
Permissions tab and both third-party dialogs from them. An operation that
changes state answers `{"snapshot": ...}` as the machine stands afterwards. One
that is refused answers `{"code", "error", "detail"}` with a status of 400 or
above; a page acts on `code`. A machine that cannot be reached, and one a
newer app set up, are answered as the machine pass-through answers them.

A policy that is not in the format this build writes is answered as `OLD` or
`NEWER` in the snapshot, and a write to it is refused (`POLICY_FORMAT_OLD`,
`POLICY_FORMAT_NEWER`). A read for a page never brings a policy up to date:
that is a provisioning pass's work, and the grant of a request for a
computer's own feature does it too.

These routes are the backend's own, under the same prefix:

| Route | What it does |
|---|---|
| `POST credentials/sign-in`, `credentials/sign-in/cancel` | Runs a browser sign-in to its end, and ends the one that runs (see [Signing in](#signing-in)) |
| `POST policy/route` | Sets where one service's requests leave from, for a machine whose doorway does not name `policy.route` (see [Proxy through my desktop](#proxy-through-my-desktop)) |
| `GET device-grants` | This computer's own grants for the workspace, or null where the grants are its machine's |
| `POST device-grants/share-path`, `stop-sharing-path`, `set-own-permission` | Shares a path of this computer, stops sharing one, and turns one permission for a computer's own feature or for the Studio API on or off |
| `POST device-grants/route-agreement` | Writes or removes the grants that let this computer send one service's requests out |
| `GET requests/<request id>` | One pending request, and the content of its dialog for a request for a computer's own feature |
| `POST requests/<request id>/resolve` | The verdict on a request for a third-party service, with the notice for the agent |

`GET /ui/api/requests` answers the pending requests of every workspace. The
routes under `policy/route` and `device-grants/` change what this computer
lets a machine do. For a machine that holds those grants in its own policy
they edit this computer's copy of that policy and push it on the condition of
the fingerprint. The writes then answer `{"snapshot", "own_permissions":
null}`: the snapshot for a machine with no doorway and a null one for a
machine whose doorway answers its own, which the page then reads from it.

### A machine that keeps its own policy and requests

A machine whose doorway names `policy.route` holds grants for third-party
services and nothing else, sets its own routes, and keeps its own permission
requests. What a workspace may use of a computer is then that computer's to
keep.

**The computer's own grants.** For such a machine,
`hosts/<host id>/latchkey_permissions.json` on this computer is this
computer's own policy: what its gateway checks a request the machine forwards
against. It holds the agent baseline, the workspace's agents as this
computer's discovery lists them, the permission that lets the machine say its
requests changed, and the grants made on this computer: shared paths,
commands, the Studio API, and the agreements to send a service's requests out.
It is never read from the machine and never pushed to it, so a grant made on
one computer does not apply on another.

- `GET device-grants` answers `{"own_permissions": [..]}` from that file, in
  the snapshot's `own_permissions` shape. For any other workspace it answers
  `{"own_permissions": null}`.
- `share-path`, `stop-sharing-path` and `set-own-permission` write the file
  alone and answer `{"snapshot": null, "own_permissions": [..]}`.
- `route-agreement` takes `{"service", "is_agreed"}` and writes or removes one
  grant for each scope of the service, with the same answer. The page then
  sets the machine's route with the doorway's `policy/route`. An agreement
  lets nothing through while the machine's route does not name this computer.
  For a machine that holds its grants itself the route is refused
  (`BAD_REQUEST`), and so is the backend's `policy/route` for a machine that
  sets its own.

The first time this computer meets such a machine it makes the file its own
(`MachineOperator.take_over_own_policy`). The machine's snapshot answers what
its policy held for the user's computers before those grants moved, as
`grants_before_split`. This computer takes from it, and from the copy it had,
the grants that name its own device id and the ones for the Studio API, drops
everything else the copy held, and records in the host's directory that it
did, so it happens once.

**Requests the machine keeps.** The backend reads each such machine's
`requests` operation when the machine appears in discovery, every ten
minutes, and whenever this computer's doorway reports a change on its
`requests/follow` stream (`latchkey/machine_requests.py`). The stream keeps
nothing for a follower that is not there, so the backend reads every such
machine once each time the stream opens. It also reads a
machine again once the page has resolved a request on it, which is what a
computer that runs the gateway instead of a doorway, and so has no stream,
relies on between the other two reads. A remote machine that discovery
reports as down is not read, and is read once it is up again. The doorway of
this computer keeps the requests of local workspaces the same way, where it
names `requests`.

`GET /ui/api/requests` and the `requests` and `notifications` frames hold the
gateway's own queue and the requests those machines keep that this computer
may answer: one for a third-party service, and one for a computer's own
feature that is addressed to every computer or to this one. A record the
gateway holds for a host whose machine keeps its requests is left out, so no
request is listed twice. Each request says whether its machine keeps it
(`is_kept_on_machine`), which is how the page knows where to send its verdict
without asking a machine it may not reach just then.
`/ui/api/inbox/resolutions` answers the machine's verdicts of the last day
with this computer's own.

The page resolves such a request on the machine's doorway
(`requests/resolve`) and then sends the agent the notice, so the backend's
`requests/<request id>/resolve` refuses one (`BAD_REQUEST`). An approval of a
request for a third-party service carries its grant in that one call, in place
of a `policy/grant` and a `policy.route` of its own (see
[End-to-end flow](#end-to-end-flow), step 6). For a request
for a computer's own feature the page first calls `/requests/<id>/grant`. The
backend files the request with this computer's own gateway under the
machine's id, approves it there, which writes this computer's file, and
answers `{"outcome", "message"}` where `message` is the whole notice for the
agent, tag included. It records no verdict and sends nothing. When the
machine then refuses the page's verdict because another client denied the
request first, the grant stays in this computer's file: the page closes the
dialog and says that the request was already denied elsewhere and that the
permission is on for this computer all the same. For a kind the workspace's
Permissions has a switch for (`file-sharing`, `remote-execution`,
`workspace`) it adds that the permission can be turned off there; for
`accounts`, which has none, it does not.
`/requests/<id>/deny` only answers the notice. The cross-computer sync below
leaves such a machine alone.

A notice that does not get to its chat is said over whatever is on screen, by
why it did not: the workspace was not reached, the workspace no longer has the
chat that filed the request (the chat app answers a 404), or the notice was not
taken for another reason. The verdict stands in each case, and the notice is
not sent again.

The machine may record a verdict whose answer never reaches the page, which
then holds a failure that does not say what became of the request. The page
reads the machine's `requests` for the verdict it holds: for a denial at
once, and for an approval when the request leaves the pending set while the
failure is on screen. A verdict that is the one the page sent stands, and the
page sends the agent its notice. Any other verdict the machine holds is
another client's, which tells the agent itself: the page says which verdict
it was. When the machine holds no verdict, or cannot be read, the approval's
failure stays up with only Close to press, and the denial is said to be still
waiting.

Whoever keeps a pending request, it is listed under, named after and answered
through the workspace on its host, which is the one approving it grants. For a
request its machine keeps that is the machine's host. For one this computer's
gateway keeps it is the host whose policy the gateway recorded as the
request's `target`: the file the filing agent's token names. The agent id in a
request's body is held to no workspace when the request is filed, so it
decides none of this, nor which machine a grant reads and is carried to, and a
request that names an agent of another workspace is logged as a warning, once.
Only a request whose recorded file is no host's policy is placed by the host
of the agent it names. A verdict this computer recorded is still placed by the
agent it records, in `/ui/api/inbox/resolutions` and for a `resolve` sent
again.

`GET /ui/api/this-computer` answers what a page joins with a snapshot to read
the grants for this computer: its device id, its hostname, the home directory,
whether agents may be allowed to run commands here, whether this build can
keep a folder in sync, and the services whose sign-in in the user's own
browser asks which account to use (`account_choosing_sign_in_services`:
Google's), which is how a permission dialog knows that adding an account of
one does not open the browser the Chrome import fills.

### The signed listener and web access

A doorway has a third listener beside the one agents reach and its owner
side: the signed listener, which serves the owner's operations to the web
client. A request to it crosses the workspace's own container, so it is
signed with the key the workspace's record holds and encrypted to the
doorway, and the doorway signs its answer. The design is
`specs/web-desktop-consolidation/phase_9_signed_path.md`; this section is
what the desktop does for it.

**Opening and closing.** The listener is open for a workspace only while the
workspace has web access, which is while it is published. The desktop tells
the doorway through one operation on its owner side,
`POST machine/web-access` (`MachineOperator.set_web_access` in
`latchkey/machine_operations.py`):

| When | What is sent |
|---|---|
| A publish, once the share materials are written, also for a workspace that was published already and for a share moved to a new address | Open |
| An unpublish, before the connector is asked for anything | Close |
| Every sync pass, for each workspace the connector lists as shared | Open, once for each host while the app runs, and again after a failure |

A doorway that could not be told fails neither a publish nor an unpublish:
the failure is logged, and the sync pass is what opens the listener of a
workspace no publish of this build reached. A host that discovery reports as
down is left for a pass that finds it up.

A pass sends nothing to a host that is asserted
(`MachineOperator.is_web_access_asserted`). A host is asserted once its
doorway took an open from this app, by a publish or by a pass. It stops being
so when this app sends that doorway a close, or an open that fails or that no
doorway takes, and the next pass that finds its workspace listed opens it
again. The tellings of one doorway go one at a time, so the last one answered
is the last one the doorway took.

A pass only opens: closing is an unpublish's. A pass reads the connector's
listing before it sends anything, so one that read it just before an
unpublish may open a listener the unpublish has just closed, and nothing
closes it until the next unpublish. That grants nothing: the listener serves
only requests the workspace's owner signed, and without a share nothing
routes the web to it. The listener of a workspace whose share was retired
from elsewhere stays open in the same way.

**Which doorway.** A workspace with a machine of its own is served by that
machine's doorway. The body is `{"is_open", "host_id"}`, and it is sent only
to a machine that was last read to name `machine.web-access` (this computer
keeps the operations each machine named, see
[Per-machine credentials](#per-machine-credentials)): a machine that runs no
doorway, or one from before the operation, costs no remote command and is
tried again once it names it. A workspace this computer hosts with no
machine of its own (local Docker, Lima) is served by the doorway this app
runs. The request then goes to its owner socket with
`X-Doorway-Host: <host id>` and the body `{"is_open", "owner_public_keys"}`,
the keys only when opening.

A workspace with no machine of its own that runs elsewhere (a Modal sandbox)
is reached from every computer of its account alike, so no computer's
doorway serves it to the web: no open is sent for it, and its record is
given no answer key. The app says so once in its log. Its agents use this
computer's doorway as before, and so do the app's own permission pages.

**Who may sign.** On a machine the doorway reads root's `authorized_keys`.
On this computer the app tells it: the one key sent is the public half of
the host's own client key, the one its record carries for reaching the
workspace (`docker_ssh_key` or `root_ssh_key`). A host that is still reached
with a key its whole provider shares has no key of its owner's alone, so it
gets no web access to this computer's doorway: the app says so once in its
log and sends no open. Only an Ed25519 key is sent.

**The answer key.** A doorway signs its answers with a key of its own, which
it makes at its first start and keeps: a machine's doorway on the machine,
this computer's in the state directory (`doorway/answer_key`). It says the
public half in its status and in its answer to `machine.web-access`. The
desktop writes it into the workspace's record, where the web client reads it
(see the workspace records in [design.md](design.md#workspace-records)).
Only an `ssh-ed25519` key line is written, and what a machine's doorway
reported only when it parses as such a key.

A machine's key is written in the step in which its doorway reports it to
this app, which is the answer to an open sent by a publish or by a sync
pass, and only when the record names another key or none
(`WorkspaceRecordStore.set_reported_doorway_answer_key`). The desktop keeps
no copy of it. A pass that sends a doorway nothing writes nothing for its
workspace, so two desktops of one account cannot write an old key and a new
one over each other after a machine's key is made again. A write that could
not be made (the connector could not be reached, or the workspace has no
record on this device yet) leaves the host not asserted, so the next pass
sends the open again and writes the key the doorway reports then. A device
that cannot write an account's encrypted parts, because it is locked or the
account has no master password, writes none: the record gets the key the
next time the doorway reports it to a device that can, at a publish or at
the first pass after the app starts.

The key of this computer's doorway is asked of that doorway once each time
the app starts it, and kept while it runs: a doorway makes its key only as it
starts. It is written when a workspace this computer hosts is published, and
on each sync pass wherever the record of such a workspace names another key
or none, which is also what names it for a workspace created here, on the
first pass after discovery has placed it on a provider.

**Reaching this computer's listener.** The backend chooses a second loopback
port when it starts the doorway and tells `mngr latchkey forward`
(`--signed-listener-port`), which keeps a second reverse tunnel beside the
gateway's in each container this computer serves, from port 1990 of the
container's loopback. A workspace registers that port as its `machine`
origin, which the desktop offers neither to open nor to share. The listener
works only while the app is running, because the doorway is the app's.

### Signing in

On the desktop a browser sign-in runs on the computer the user sits at, so the
backend runs it, as a program it starts and can end (the web client's runs in
a sandbox: see [Signing in from the web](#signing-in-from-the-web)). `credentials/sign-in` takes
`{"service", "account", "is_new_account", "method"}` and answers
`{"snapshot", "account"}` when the sign-in has ended; `account` names the
account to sign in again, or is null for one the browser names,
`is_new_account` says the sign-in is for another account of a service that
has one, and `method` names a way to sign in that the service has beside its
own, or is null for its own (400 `BAD_REQUEST` for a method the service does
not have). The methods are `libs/mngr_latchkey`'s
(`SIGN_IN_METHODS_BY_SERVICE`): GitHub has `APP`, the sign-in through
[the GitHub app](#the-github-app), and no other service has one yet.
A sign-in the page cancelled answers 409 `SIGN_IN_CANCELLED`, and one
that failed 422 `SIGN_IN_FAILED` with latchkey's reason in `detail`. One that
finished without it being known which account it stored (the user signed in to
an account the service already had) answers 422 `SIGN_IN_ACCOUNT_UNKNOWN`.

- For a workspace on this computer the sign-in runs against this computer's
  own latchkey directory.
- For a remote machine with no doorway it runs against this computer's copy
  of the machine's store, and the account is then pushed to the machine.
- For a remote machine whose doorway names `credentials.add` it runs in a
  directory made for this one sign-in, which shares this computer's browser
  session, key and plugins and names the machine's registered services, each
  written from the registration the machine's catalog answers (its origin, its
  header, and its sign-in with the flow's own parameters). The
  one account is exported from it under a key made for the delivery and
  handed to the doorway's `credentials/add`, and the directory is removed.
  The machine's own key is not read for it.

Which browser opens, and what is prepared for it, is decided here from the
directory the sign-in runs against (`latchkey/sign_in.py`, and
`Latchkey.auth_browser` in `libs/mngr_latchkey`):

- A service whose `latchkey services info` reports the `systemBrowserLogin`
  capability is signed in to with `--system`, in the user's own browser, where
  they are usually logged in already. Any other service, and one whose
  capability could not be read, opens the browser latchkey controls.
- Another account of a service that already has one (`is_new_account`) needs
  a sign-in where the user can pick an account other than the one logged in.
  A Google sign-in asks which account to use (latchkey >= 3.26 requests
  Google's account chooser), so it opens in the user's own browser like the
  first one. Any other service opens the browser latchkey controls, with an
  empty session, so the sign-in does not land on the account that is logged
  in already.
- A sign-in that names a `method` is decided by neither of the first two: it
  is an authorization in the user's own browser, another account's included
  (GitHub's `APP`: see [The GitHub app](#the-github-app)).

A sign-in that could take its OAuth client, its redirect URI or its state
payload from the store is handed a preparation of its own instead
(`--with-preparation`, built by `build_sign_in_preparation`), which stands in
for the service's stored preparation and for the credential of the account the
sign-in names. An account stored by a sign-in from the web in the owner's own
browser (see [Signing in from the web](#signing-in-from-the-web)) carries the
page the app hosts and a payload that sends the callback to the web client,
and a sign-in on a computer that reused them would never return to it.

- A Google service (`google-gmail`, `google-calendar` and the like) is always
  signed in to with the OAuth client the app provides. An account that was
  stored with a client its owner once created in a Google Cloud project of
  their own moves to the app's client when it is signed in to again.
- An MCP server's sign-in always names the page the app hosts as its redirect
  URI, and registers a client with the server each time, for a stored account
  too.
- Any other service signed in to in the user's own browser is handed the empty
  preparation. Ramp is the exception: latchkey takes no preparation for it,
  and its sign-in reads nothing from the store.
- Any other service in the browser latchkey controls is signed in to against
  whatever its store holds, and has latchkey's own `auth browser-prepare` run
  for it when latchkey asks for one.

#### The GitHub app

GitHub is signed in to in one of two ways. The default is latchkey's own: in
the browser latchkey controls, where it creates a personal access token with
broad scopes in the user's account. The other authorizes the Imbue Studio
GitHub app (`latchkey auth browser github`, with the app as its
`--with-preparation`), where GitHub asks which account to continue as, another
account's sign-in included: on a computer in the user's own browser
(`--system`), and from the web in the browser the sign-in's sandbox streams
(see [Signing in from the web](#signing-in-from-the-web)). The app's tokens
reach only the users, organizations and repositories the app is installed on,
so it is for a user who wants to choose what the connection reaches. It asks
more of the user (authorizing an app, and installing it), which is why it is
not the default.

The app is offered where a GitHub sign-in is, and nowhere it is not asked for:

* A GitHub request's dialog ends, under its buttons, on an **Advanced**
  section that starts shut. Opened, it has one switch, "Sign in with the
  Imbue Studio GitHub app", off. With it on, Approve authorizes the app in
  place of creating a token, and the section stays open, so a choice of the
  app is never out of sight. Turning the switch off leaves the section open,
  so the switch does not vanish as it is used. The section is there only
  while Approve is about to run a browser sign-in.
* Add connection offers it from the arrow beside GitHub's Connect or Add
  account button (see [Permissions tab](#permissions-tab-per-workspace)).

An account the machine holds through the app (its credential type is `oauth`;
a created token's, and a pasted one's, are of other types) starts the dialog's
switch on when it has to be signed in to again, so that signing in again does
not widen what its credential reaches unless the user turns the switch off.
The credential type is also what tells the two ways apart afterwards, in
`latchkey services info github` and in a machine's snapshot.

Authorizing the app installs it nowhere, and a sign-in does not check for an
installation or wait for one: which account or organization the user means to
reach is not known then. The dialog and Add connection both name where it is
installed, `https://github.com/apps/imbue-studio`, and an agent whose GitHub
requests reach nothing tells the user to install it there (the workspace's
`connect-external-service` skill says when), or, where the app cannot be
installed, to connect GitHub the default way or with a personal access token.

The app is handed to the one sign-in that authorizes it and never registered
with `latchkey auth prepare`. A registered app (its "preparation") stays in
the store the command ran against, latchkey has no command that removes it
alone, and from then on it authorizes the app in that store whichever way it
is asked to sign in; a preparation handed to a sign-in is not stored. For the
same reason a sign-in that creates a token never names the account it signs
in again: an account that holds the app's tokens carries the app, and latchkey
would authorize the app again for it (`Latchkey.auth_browser` and
`auth_browser_github_app` in `libs/mngr_latchkey`).

Latchkey can run GitHub's sign-in in the user's own browser only with an app
to authorize, so its `services info` never reports the capability, and the page
leaves the Chrome import out of a sign-in through the app by asking what the
dialog is about to do.

### Signing in from the web

A browser tab has no browser latchkey could drive, so the web client signs a
workspace in to a service in a **sandbox**: a short-lived machine that Imbue
runs on Modal, built from the workspace template, which runs latchkey's
browser sign-in on a streamed desktop
(`specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md`), or, for a
sign-in that is a plain OAuth redirect, with the login page in the owner's
own browser. Both
callers of a sign-in, a request's Approve and the Permissions tab's Add
connection, wait on it as they do on the desktop.

- **Who runs the browser.** The connector claims a sandbox for the account
  and hands the tab its two addresses. The tab makes the three secrets of the
  sign-in itself: the key the account travels under, and a token each for the
  sandbox's service and its streamed desktop. The connector is given the
  digests of the two tokens and never a token, the key or a credential. Modal
  and Imbue can read what is in a sandbox for as long as it lives, so the
  layer says where the browser runs: its title reads "Sign in to <service>
  via remote desktop", and the info button beside it opens a dialog that
  explains the remote desktop. Starting the sign-in is the owner's consent,
  and none is stored.
- **The layer.** The shell draws the streamed browser in a frame, in a layer
  over the request's dialog and the Settings
  (`specs/sign-in-layer-cleanup/spec.md`). Its header is the title with its
  info button and a close button in the corner; a countdown of the ten minutes
  a sign-in has ("N:NN left to finish signing in") with "Open in new tab"
  after it, which opens the same browser in a tab of its own; and the "Save
  login" checkbox with an info button of its own, on a row of its own on a
  phone and at the right end of the countdown's line on a wide window. On a
  wide window the frame keeps the browser's shape, 1288 by 806,
  scaled to fit; on a phone it takes the rest of the screen under the header,
  with the picture anchored to its top. The close button ends the sign-in and
  destroys the sandbox. Escape never does, since a stray one meant for the
  streamed browser must not end the sandbox: with a help dialog open it
  closes that dialog alone. A click outside the layer does nothing. A login
  that failed is tried again in the same sandbox, and a sign-in whose time
  ran out starts over in another.
- **Delivering the account.** The tab asks the sandbox how the sign-in stands
  once a second, reads the one account it stored, and hands it to the
  workspace's machine with the doorway's `credentials/add`, as the desktop's
  backend does. A delivery that did not reach the machine is sent again from
  the layer, with no second login.
- **Remembering the browser.** A machine keeps a browser between sign-ins
  unless its owner chose otherwise, with the layer's "Save login" checkbox,
  which starts checked until the owner has unchecked it for that machine. The
  choice is kept on the machine, beside the browser. A remembered browser is
  handed to the sandbox when the sign-in starts (`browser-state/export`), so
  a second service is a consent click, and taken back when it ends
  (`browser-state/import`). A browser too large for a machine to take back is
  left out, as is one the machine refused: the account is stored all the
  same, the sign-in ends as any other, and the failure is logged in the
  browser's console. A sign-in of another account of a service that has one
  starts from an empty browser and carries none back.
- **A workspace on the user's own computer** is signed in to the same way.
  That computer's browser is never handed to a sandbox, so its sign-in always
  starts from an empty browser, and the layer offers no remembering.
- **When a sandbox is claimed.** A request's dialog that will run a sign-in
  has a sandbox made ready as it opens, loaded where it cannot be seen and
  holding nothing of the owner's, and gives it up if the dialog closes with
  no sign-in asked for. Add connection claims one when Connect is pressed.
- **In the owner's own browser.** A sign-in that is a plain OAuth redirect
  shows no browser of the sandbox's: its login page opens in a new tab of the
  browser the owner runs the web client in, where they are logged in already
  and have their password manager and passkeys
  (`specs/web-own-browser-sign-in/spec.md`). The sandbox still runs latchkey,
  which builds the login page's address and exchanges the code the login
  ends with, so the account is delivered as for any other sign-in. A sign-in
  runs this way when all of these hold (`src/machine/signInBrowser.ts`):
  - the sandbox's answer to its session lists `OWN` among its
    `sign_in_browsers`, which a sandbox does when its tier's deploy gave it a
    callback payload
    ([deploy/setup/sign-in-relay-key.md](./deploy/setup/sign-in-relay-key.md));
  - the machine's catalog says the service's sign-in runs in a system
    browser (`sign_in.is_system_browser_supported`);
  - it is not another account of a service that has one, which is signed in
    to in the sandbox's empty browser, and names no `method`;
  - the service is not on the list of those whose sign-in is known not to
    work this way: Ramp, whose login returns to a loopback address and a path
    of its own, and for now every Google service, for which the app has no
    OAuth client that Google lets redirect anywhere but to a loopback address.

  The layer then has no frame, no "Open in new tab" and no "Save login". Its
  title is "Sign in to <service>", and under it a sentence says that the
  owner signs in in their own browser and that Imbue finishes the sign-in on
  a machine it runs on Modal. A button, "Continue to <service>", is a link
  that opens the login page in a new tab, and once pressed reads "Open the
  sign-in tab again". The provider redirects to the page the app hosts for
  redirects, which forwards to the web client's own callback address,
  `/web/sign-in-callback`, with the callback in the address's fragment, so
  the connector is sent none of it. That address needs no account: it leaves
  the callback in the origin's `localStorage` under the sign-in's `state`,
  and says that the tab can be closed. The waiting tab takes the entry when
  it hears of it, when it is seen again, and each time it asks the sandbox
  how the sign-in stands, hands it to the sandbox (`POST /sign-in/callback`),
  and from then on follows the sign-in whether or not anyone looks at it, so
  the account is on the machine before the owner comes back. Nothing of a
  browser is sent to the sandbox or taken back, and the machine's choice of
  remembering one stays as it was. An entry nobody took is removed after
  twenty minutes.
- **A sign-in by a method.** A sign-in that names a `method`, as one through
  [the GitHub app](#the-github-app) does, names it to the sandbox too, and
  is authorized in the sandbox's browser like any other sign-in there. A
  sandbox's sign-in request ignores a field it does not know, so one whose
  image was baked before methods would run the service's own sign-in in the
  method's place, and create a token where the app was asked for. A sandbox
  therefore lists the methods it runs, by service, in what its health
  answers (`sign_in_methods`), and the tab reads that before it names one. A
  sandbox that does not list the method for the service is given up, and the
  sign-in fails saying that this workspace's sign-in browser cannot sign in
  to the service that way yet.

An account that has claimed as many sandboxes as it may for now, and a tier
with no sandbox to lend, are told that the service can be connected from
Imbue Studio on a computer. The offer to import Chrome's cookies needs the
user's computer and is not offered on the web.

## Skipping the login: importing Chrome sign-ins

The browser a sign-in opens is latchkey's own, with its own session, so out
of the box the user logs in to every service afresh, however many times they
have done so in their everyday browser. Latchkey (>= 3.16) can instead start
from what Google Chrome already has: `latchkey auth import-chrome` copies the
cookies of the user's default Chrome profile, and the localStorage of the
login pages of the services latchkey knows, into the encrypted browser state
(`browser_state.json.enc`), which every machine store shares with the
desktop's, so one import serves every machine's sign-ins. Chrome itself is
not changed. The run takes tens of seconds (the profile is copied and read
back through a headless Chrome) and needs Chrome installed with a default
profile. Without one, latchkey gives no code, so the desktop client
recognizes its wording and answers `is_chrome_missing` on the result: the
user is told "Imbue Studio couldn't find Google Chrome's cookies on this
computer.", with latchkey's reason behind See details and no Report a bug,
and the dialog leaves out "Try again", which cannot help until Chrome is set
up.

Imbue Studio offers it **once**, at the moment it is worth the most: the
first Approve that is about to open latchkey's browser for a sign-in (nothing
signed in to the service yet, the account picker on "Add account" for a
service other than Google, or a custom service with a login URL). A sign-in
that opens the user's own browser instead (see [Signing in](#signing-in)) is
skipped over: the import fills only the browser latchkey controls, and the
user is already logged in to their own.
Before submitting the approval, the dialog asks
"Import your Chrome cookies?", says the import is optional, and gives two
answers, of which going on without the import is the prominent one -- the
import copies every cookie Chrome holds, which is more than most sign-ins
need, so it is for a user who wants it rather than the default:

* **Skip import** (the primary button) goes straight on to
  the sign-in. Clicking the backdrop instead approves nothing, leaving the
  Approve button for a click that means it.
* **Import from Chrome** runs the import, showing progress, and then goes on
  to the sign-in, whose browser window is now already logged in. A failed
  import shows why and offers "Continue to sign in" (or a retry); nothing
  has been approved yet either way.

On macOS 27 and later the OS lets no application without **Full Disk
Access** read Chrome's profile, so the import is refused outright (an
`EPERM` with no prompt) until the user grants that permission by hand; no
API or entitlement can ask for it. Latchkey (>= 3.19) reports this as a
coded failure (`CHROME_PROFILE_NOT_READABLE`, a JSON object on stderr),
which the desktop client passes through as `error_code` on the import's
result. Latchkey gives the same code to any OS that refuses the read (a
plain file-permission problem gets it on Linux), so the desktop client,
which runs where latchkey ran, also says whether Full Disk Access is the
fix (`is_full_disk_access_needed`: that code, on macOS). Both the dialog
and the Settings panel then show what to do instead of a bare error. On a
Mac: open System Settings > Privacy & Security > Full Disk Access (an "Open
System Settings" button opens that list directly in the desktop app), turn
on Imbue Studio, then quit and reopen the app and run the import again from
Settings. Elsewhere: make Chrome's profile folder readable by the account
running the app, then run the import again from Settings. Latchkey's
sentence, which names the folder, is behind See details in both cases; there
is no Report a bug, since the steps are the fix. The dialog leaves out
"Try again" in both cases, since nothing changes until the permission has
been granted.

Shown is what counts: the desktop client records the offer as made
(`is_browser_import_offered` in `~/.minds/config.toml`) as soon as the
question is up, so a user who waved it away is not asked on their next
Approve. A user who has already signed in through the browser on this
computer has already paid the login the offer exists to skip, so the first
time the offer is asked about, latchkey's browser state
(`browser_state.json.enc`, written only by a completed sign-in or by the
import itself) counts as the offer having been made, and is recorded as such;
the import stays reachable from Settings. The offer is a convenience, so an
Approve never waits on a backend that cannot say whether it is due, and an
installation with no settings storage is never asked. Whether the offer is
due is read from
`GET /ui/api/settings/browser-import`, the mark is
`POST /ui/api/settings/browser-import/offered`, and the import itself is
`POST /ui/api/settings/browser-import`, which blocks for the run like the
sign-in an Approve runs and answers 200 with latchkey's outcome, success or
not; the same run marks the offer as made.

For later, and for running it again once Chrome has new sign-ins, Settings
has a **Browser cookies** section with the same import behind an "Import
from Chrome" button, its outcome shown beside it.

## Creating a connection an agent asks for

Most third-party services come from Imbue Studio's shipped catalog. When an agent needs
a domain that catalog has no entry for, it can ask for the connection to be
*created*: it submits a `custom-service` permission request naming the domain
and, optionally, how the service signs in through a browser. One Approve both creates
the connection and grants the asking workspace access to it.

The dialog is the simplest of the kinds, and deliberately so:

* It is headed by a globe and "Storing credentials for **the origin**" -- there is no display-name field
  on the request, here or on the wire. A custom service is labelled by its
  domain everywhere it is named, because that is the one string that cannot
  misdescribe what the connection reaches. The agent's rationale is the only
  agent-authored text on screen, and it appears under **Reason** as the agent's
  claim rather than as the app's description of the service.
* There is **no account picker**: the workspace's machine has no account for
  the service yet, whether the service is being created or this computer
  already has it, and the sign-in (or the typed credentials) establishes the
  one the grant rides on.
* There is **no permission editor and no "Adjust" link**: the grant is
  all-or-nothing on a scope already pinned to a single domain, so there is
  nothing to narrow.
* When the request carries a browser sign-in, the dialog names the URL the
  browser will open, and Approve reads "Sign in & approve". Which browser
  opens is decided the way it is for a predefined service (see
  [Signing in](#signing-in)): a service whose `services info` reports the
  `systemBrowserLogin` capability (an MCP server's OAuth sign-in) signs in
  through the user's own browser, any other through the browser latchkey
  controls.
* When it does not, credentials still have to be established -- "no sign-in
  flow" does not mean "no credentials", since Latchkey refuses a request to a
  registered service with nothing stored, so a domain with genuinely no
  authentication is not reachable this way. Unlike a catalog service, the form
  cannot be part of the first render: the service does not exist yet, so it has
  no credential command to build inputs from. The first Approve therefore
  registers it and comes back asking, and the second supplies the values -- the
  same two-step a catalog service falls into when its credentials turn out to
  need typing (see [Manual credential entry](#manual-credential-entry)). A
  rejected value re-shows the form with the reason, rather than failing the
  request.
* When the agent also asked for the connection's requests to leave through
  this computer, the dialog draws the **Proxy through my desktop** switch a
  predefined request gets (see [An agent asking for a
  proxy](#an-agent-asking-for-a-proxy)).

Approving is a sequence of the owner's operations (see [The owner's
operations](#the-owners-operations)), sent by the page: `services/register`
registers the service on the workspace's machine unless that machine already
has it, `credentials/sign-in` or `credentials/add` connects an account there,
`policy/grant` writes the grant -- the account-scoped rule plus the scope's
own definition, since a custom scope is not a Detent builtin -- and
`requests/<request id>/resolve` records the verdict and drops the gateway's
pending record. The gateway's `permission-requests` extension decides nothing
about a custom service beyond the shape of the request. A failure at any step
leaves the request **pending** with no response event, so the user can fix the
problem and click Approve again and the agent is never told it was denied.
Denying registers nothing and leaves no trace of the proposed service.

A second workspace on the same machine asking for an origin some earlier one
connected is the common case, not an error: its own gateway has no service for
the origin, so `custom-service` is the only request it can make. The dialog
then says the connection already exists on that machine and names the sign-in
of the registration the machine has -- the request's `login` counts only for a
service being created -- and approving connects that workspace to the service
as it is. A workspace on another machine creates the service afresh there, as
its own request describes it: the same origin on two machines is two
connections, each with the header its own request asked for.

What the request may name is deliberately wide: a private network may call
its services whatever it likes, and the dialog shows exactly which origin is
being approved. The domain is a bare ASCII hostname -- dot-separated labels of
letters, digits and hyphens, so a single label, a private suffix or an IPv4
address are all fine, and a non-ASCII name arrives as its punycode -- with
three refusals: anything beyond a bare host (a scheme, port, path, underscore
or wildcard), a name longer than DNS allows, and the gateway's own address. The
request names the scheme, `https` or `http` -- the latter for a service on
a private network with no certificate; the dialog shows the resulting origin rather than the bare domain,
and says outright when it is plain http, since that is the difference between
credentials sent encrypted and in the clear. The grant pins both the domain and
the scheme, so it covers exactly the origin the dialog showed.

A browser sign-in is a `login` object described the way `latchkey services
register` takes it: `url`, `flow` (`cookie-capture`, `token-capture` or `mcp`)
and `flow_params`, the flow's own parameters keyed as latchkey keys them
(`cookieKeys`/`cookieUrl`; `tokenUrl`/`tokenField`/`header`;
`mcpEndpoint`/`tokenEndpoint`/`registrationEndpoint`/`scopes`/`issuesRefreshTokens`);
all three are required inside it, and the object is omitted for a service with
no browser sign-in. It is not passed through blind: the gateway and the
desktop both deserialize the parameters against the flow's schema and refuse
an unknown key. For the capture flows, every URL -- the login page,
`cookieUrl`, `tokenUrl` -- may use either scheme but must be on the approved
domain, a subdomain of it, or a parent domain of it (with at least two labels,
so never a bare top-level domain), so where the browser goes and where the
captured credentials apply is always the party the dialog named. Parents are
allowed because a service often signs in at the domain it hangs off; siblings
(`api.example.com` for `mcp.example.com`) are not, since telling one from an
unrelated domain would need a public-suffix list. What passes is registered
exactly as the agent sent it.

The `mcp` flow is held to different rules, because its endpoints mean
different things. Its `mcpEndpoint`, where the stored tokens are *used*, must
be on the approved origin itself (same scheme, exactly that host, no port):
Latchkey only injects a custom service's credentials into requests under its
base URL, which is always that bare origin, so an endpoint anywhere else would
be signed in to but never usable. Its OAuth endpoints -- the login `url`, which
is the authorization endpoint, plus `tokenEndpoint` and `registrationEndpoint`
-- are not held to any domain, because real MCP servers routinely keep their
authorization server elsewhere (Trello's is Atlassian's; Supabase's is at
`api.supabase.com`). They need checking all the same: the token endpoint
receives the authorization code together with its PKCE verifier, so an agent
naming the real sign-in page with a token endpoint of its own would be handed
the user's tokens, and the dialog shows only the login page. So `services/register`
checks them against what the server publishes
(`imbue.mngr_latchkey.mcp_metadata`): it reads the MCP endpoint's
protected-resource metadata (RFC 9728, at `/.well-known/oauth-protected-resource`,
path-aware form first) for its authorization servers, then each server's
metadata (RFC 8414 or OpenID Connect discovery) for its endpoints, and the
request passes only if some published server has exactly the three it names.
Trust is anchored at the origin the user approves. A server that publishes
nothing gets the capture flows' domain rule instead. A registration the metadata
contradicts, or that the domain rule refuses, is refused with `LOGIN_MISMATCH`
and the endpoints the server publishes, and nothing is registered. Nothing the
user can do makes it right, so the approval itself denies the request, with a
notice that names the endpoints the server publishes, and the agent asks again
with the corrected sign-in. The gateway checks
only the shape of these three at request time, since it cannot make that walk
before the user has even seen the request.

A service with no browser sign-in may instead name the header the pasted token
is sent as: `header`, a header line with `{token}` where the value goes
(`X-Api-Key: {token}`), which defaults to `Authorization: Bearer {token}` when
absent. The gateway and the desktop hold it to the same rule as `token-capture`'s
`header` -- an RFC 7230 header name, a colon, the placeholder after it -- and
refuse `Host`, any `X-Latchkey-*` header, and a `header` sent alongside `login`,
since a login flow supplies its own credential shape. It rides the service's
`registeredServices` entry under a key of Imbue Studio's own (`mindsCredentialHeader`),
so a second workspace on the machine asking for the origin sees the registration's header
rather than its own guess, and the credential form stores the typed token under
that header rather than as a bearer. The dialog shows the header behind a
collapsed "How this will be sent" disclosure, so a user handed an `X-Api-Key`
can check it against the provider's documentation; a browser sign-in shows no
disclosure.

Such a service may also carry `credential_instructions`: the agent's note on
where the user finds the credential (the settings page, which scopes to tick),
at most 500 characters and refused alongside `login`, since a sign-in has
nothing to paste. The credential form shows it between Imbue Studio's own instruction
and the inputs, under "From the agent", as plain text -- markup and links stay
inert, because it is the agent's claim inside Imbue Studio's own dialog, like the
rationale -- and keeps it up after a rejected attempt. Unlike `header` it is not
stored on the registration: it belongs to the request that asked.

Some valid names still get a warning line in the dialog, in place of the old
hard refusals: a reserved name nothing answers to (`.invalid`, `.test`,
`.example`, `example.com` and its siblings, `.onion`), a name the workspace
machine's own network resolves (`localhost`, a single label, `.local`,
`.internal`, `.lan`, `.corp`, `.home`, `.home.arpa`), any IP address, and a
punycode label that could look like another site. The classification is the
front end's (`domainWarning` in `src/machine/customServiceDialog.ts`) and is
advisory: nothing is blocked, and the
line is worded as "make sure you know what this is", since a private network
calls its services what it likes.

A connection whose sign-in is one of the capture flows gets one more line,
under the dialog's header: "This connection may rely on an unofficial API.",
with a "See more" that opens what that can mean underneath: many such
connections work fine, but one could stop working without notice and, in rare
cases, the service might restrict the account. The line is there because a
cookie or token captured from a signed-in browser is what the service's own
website uses for itself, so what it reaches may be an API the service does not
document or support. It is the same concern as an [experimental
connector](#experimental-connectors)'s, only uncertain rather than known, so it
is drawn a tone quieter: an information glyph and muted text where the
experimental warning has a warning sign and its colour. An `mcp`
sign-in and a pasted token get no such line, and for a service the machine
already has it is the registration's flow that decides, as it is for the
sign-in itself.

An agent is not supposed to ask for a domain some *other* service already
covers, and does not need Imbue Studio to stop it: Latchkey answers that question
first. A request to a domain no service covers fails with `No service matches
URL`, and that is the only error the workspace's `connect-external-service`
skill (its latchkey reference) treats as grounds for asking to create a
connection; an error naming a service sends it to an ordinary permission
request instead. Were one to slip through anyway, the duplicate is inert
rather than dangerous -- Detent takes the first rule whose scope matches, so
the second never applies.

Once created, a custom service is an ordinary connection of its machine: it
appears in the Permissions tab of every workspace on that machine with its
account, its access can be revoked there, and it is offered under Add
connection on that machine and no other. Latchkey re-reads its registrations
on every request, so the new service is usable immediately, with no gateway
restart.

A custom service belongs to the machine it was created on, the way its
credentials do. A remote workspace's machine keeps its own `config.json`, and
the service reaches it when `services/register` runs, in a change that carries
nothing else, no credential and no policy: the machine's config is read, and
installed again with the one service registered. The push of the service's
credential installs the registration again, ahead of the credential, because
a gateway with no entry for a service cannot route a request to it. Reading
the machine first, rather
than pushing this computer's idea of its config, is what keeps the services
another of the user's computers created on the machine; the bundled
registrations and the hidden built-in services reach it at provisioning, which
also leaves its custom services as they are. A computer still running an
older Imbue Studio pushes this computer's own registrations instead, so until
it upgrades its connects can drop a service a newer computer created on the
machine; reconnecting, or approving the next request for the origin, puts it
back. Reading is symmetrical: opening
the workspace's Permissions tab reads the machine's registrations back along
with its credentials, so a second computer sees the connections the first one
created there, and one either computer removed is gone for both. This
computer's own browser and keyring settings never travel. A custom service the
machine's store has no registration for is refused rather than pushed, since
the machine could never use its credentials.

**Signing out of a custom service's last account deregisters it** from the
machine -- its config read and installed again without the service, in the
same change as the clear -- and from the machine's store here once the
account's grants have been stripped. A registration nothing is connected to
would only make the next request for the origin reuse what an earlier one
asked for -- its header in particular -- however the new request asks to send
its token; removed, the next approval registers exactly what that request
describes. A custom service another account is still connected to stays
registered.

## Manual credential entry

A service latchkey cannot sign in to through a browser advertises an
example of the command that stores its credentials, with each value the
user has to supply written as an angle-bracketed placeholder -- e.g.
`latchkey auth set-nocurl aws <access-key-id> <secret-access-key>`. The
catalog names those placeholders for each service
(`sign_in.credential_fields`, read out of the example by
`imbue.mngr_latchkey.credential_commands`), and the front end turns them into
**one labeled input per placeholder**, so the dialog shows the form at once.
Approve sends the typed values with `credentials/add`. The machine's side
(its doorway, or the backend for a machine with none) substitutes them into
the command, runs it with `--account <selected account>` (a global latchkey
option, so it precedes the subcommand) against the machine's own store, asks
latchkey over the network whether the account works, and answers the
snapshot. One click, no terminal, and the credentials land in the store the
workspace's agents read.

Details worth knowing:

* The command itself is **never shown**: it is an implementation detail,
  and the user only ever sees the values it needs. It is built as an argv
  list (no shell), so a pasted value is never re-interpreted, and the
  filled-in argv is never logged.

* The form belongs to the *selected account*: each account choice carries
  `is_credential_setup_needed`, so switching from a not-yet-connected
  account to a working one hides the form (and re-enables Approve) without
  a round trip. Approve stays disabled while any input is empty.

* A service that *can* sign in through a browser gets the same form, as an
  alternative, when latchkey reports `set` beside `browser` for it and it
  advertises a usable `setCredentialsExample` (GitHub's is a bearer token,
  GitLab's a `PRIVATE-TOKEN` header); the catalog then names the fields
  for it too, next to `is_browser_supported`. A service whose
  `services info` probe does not answer is assumed to sign in through a
  browser and is offered no form, since nothing says it takes set
  credentials. The sign-in stays the default: the dialog keeps the form out
  of the way and offers a footnote under the Approve and Deny buttons,
  right-aligned with them behind a hairline ("Already have a token? Paste
  it instead of signing in"), while the selected account needs credentials
  at all and no approval is running; taking it shows the form (its
  instruction minus the "does not support browser sign-in" opening a
  service with no sign-in gets), drops the "Sign in &" from Approve, and
  puts the way back ("Sign in through the browser instead") on the form
  itself. The copy names what the form asks for -- its inputs, as latchkey's
  placeholders label them: "a token" for every browser service in the
  catalog, "the access key id and secret access key" were a service to ask
  for several -- and never says "credentials", which would read as a
  username and password the dialog does not ask for. An Approve that carries typed
  values sends `credentials/add` whatever the service could have done, so
  no browser opens that the user chose not to. Each request starts
  on the sign-in again. A browser service whose example yields no inputs
  (Slack's names an example token rather than a `<placeholder>`) is simply
  offered no alternative, rather than an error it has no need of. Add
  connection offers the same alternative, behind the arrow beside a
  service's Connect button (see [Permissions tab](#permissions-tab-per-workspace)).
  A GitHub dialog's [Advanced section](#the-github-app) sits under this
  footnote, and goes away with the sign-in once the form is up.

* The account the credentials are stored under is the one the dialog's
  **Account** dropdown selects. The dialog has two shapes, not three:
  with nothing signed in there is no dropdown at all and Approve reads
  "Sign in & approve", so the browser hop is not a surprise; with anything
  signed in -- one account or several -- the dropdown appears, the account
  the grant will ride on already selected and "Add account" last. A lone
  account is not a third arrangement: a service can hold several accounts,
  so a review that named none would leave which one unsaid. Approve reads
  "Sign in & approve" whenever the selected choice has no usable
  credentials: "Add account", an account the agent asked for that is not
  connected here, or a stored one marked "(needs sign-in)". A sign-in that
  names no account stores whichever one the user signs in as, so the sign-in
  for an account the agent asked for can come back as another one: nothing
  is granted then, the account it stored stays and joins the dropdown, and
  the dialog names both, so the user signs in again or chooses the other
  account. Choosing
  "Add account" leaves the dropdown in place, so the choice can be taken
  back; nothing is signed in until Approve. A service with no accounts yet resolves to latchkey's
  unnamed default account; "Add account" on a service that already has
  one also asks for an **account name**, since a manual connection cannot
  discover it the way a browser sign-in does. The name is the caller's:
  `credentials/add` stores the account under the name it is sent.

* Two different things can go wrong, and they read differently:

  * The value is **malformed** -- the service's own shape check rejects it
    (`latchkey auth set-nocurl` exits non-zero, e.g. "doesn't look like an
    AWS access key ID"), and `credentials/add` answers `CREDENTIALS_REFUSED`
    with latchkey's reason in `detail`. The form says Imbue Studio couldn't store those
    credentials and to check them and approve again, and the explanation
    sits behind See details, minus the usage lines latchkey appends: those
    either restate a terminal command Imbue Studio never shows or, for AWS,
    print the bare `<access-key-id>` placeholder as the "example", which is
    worse than nothing next to an input already labelled that way.
    `describe_credential_command_failure` does that trimming (and caps a
    crash dump).

  * The value is **well-formed but wrong** -- mistyped within the accepted
    shape, or revoked, rotated or expired. `auth set` only validates the
    shape, so these store fine and only fail when latchkey actually calls
    the service. `credentials/add` therefore re-reads the *online*
    `services info` after storing and answers `CREDENTIALS_UNUSABLE` unless
    the account's credentials come back usable, and the approval stops there. Note that a service Imbue Studio cannot reach reads the same
    way (latchkey reports any failed check as `invalid`), so the message
    names that possibility too, and says to correct them if needed and
    approve again. The credentials stay stored either way, so a later
    Approve re-checks them.

  In both cases the form comes back with the typed values intact and the
  reason in place of its instruction -- as an error notice with no Report
  a bug (fixing the values is the remedy), and scrolled into view with the smallest
  movement that shows it, since the form sits above a permission list that
  can leave it off-screen from where the Approve button is. The scroll is
  handed out once per failed approval, so later redraws never fight the
  user's own scrolling. An outright `FAILED` approval (a browser sign-in
  that did not complete) gets the same treatment on its own notice.

* If the example has no `<placeholder>` at all (or is not a latchkey
  invocation), there is nothing to ask for: the dialog shows that as an
  error and offers **no Approve button**, leaving Deny as the only action.

## Desktops

A user may run Imbue Studio on several computers at once, and each of them connects to
every remote workspace's machine with a reverse SSH tunnel of its own (the app
hands the forward supervisor its device id, under which the supervisor announces
this computer to each machine every discovery cycle). The workspace's gateway
therefore knows the user's desktops, and lets a workspace address them:

* `GET /devices` on the gateway lists every desktop the gateway knows,
  `{"devices": [{"device_id", "hostname", "last_seen_at"}, ...],
  "announcement_interval_seconds": 30}`, most recently heard from first. A
  connected desktop refreshes its entry every interval, so how stale an entry
  is says how likely that desktop is to answer; the gateway leaves that
  judgement to the caller. Every agent may read it: it is part of the baseline.
* An `X-Latchkey-Device` header on a `/permissions`, `/permission-requests` or
  `/minds-api-proxy` request says which desktop it is for: one device id; `*`
  for every desktop; or a comma-separated list of ids, of which unknown ones
  are ignored. When the two plural forms come down to no desktop, the answer
  is a 503; when they come down to a single desktop, its response comes back
  as is; otherwise the request goes to each desktop and
  the answer holds the responses side by side (`{"responses": [{"device_id",
  "hostname", "status", "content_type", "body"}, ...]}`, a desktop that could
  not be reached carrying an `error` instead), and only that aggregated answer
  carries the `X-Latchkey-Multiple-Desktops-Matched: true` response header.
  A request that goes to several desktops is read whole by the machine, and so
  is each of their responses, so each may be at most 1 MiB: a longer request
  is answered a 413 and reaches no desktop, and a desktop that answers more
  carries an `error` in place of its body. A request for one desktop is
  streamed and has no such limit, unless it files a permission request
  (`POST /permission-requests`): the machine reads that whole to give it its
  id, so it and each desktop's response to it are held to 1 MiB whatever
  desktops it is for.
  Without the header the request goes to the most recently announced
  desktop, which is what every workspace built before the header did, so
  nothing has to change at once. The exception is `GET /permissions/self`:
  without the header the workspace's machine answers it itself, from the
  policy it enforces, so an agent can read its permissions while no desktop
  is reachable. A desktop that has gone to sleep is refused
  quickly rather than waited on: the machine's sshd drops its tunnel within 90
  seconds of it going quiet.

Sharing files follows from it. Each desktop serves its own files under its
device id (`/api/v1/files/<device id>/<absolute path>`, refusing any other
device id with a 404), and a `file-sharing` grant names the desktop whose file
it shares: the desktop gateway that receives the request mints it for its own
device id, so a workspace asks a particular desktop for a path by sending the
request there, and one desktop can never grant access to another's files. The
grant message names the device. A desktop's **Local files** pane lists only
its own grants, since a remote workspace's policy also carries what the user's
other desktops shared with it.

Workspaces built before desktops were told apart keep working. They reach a
shared file at `/api/v1/files/<absolute path>`, with no device id, and each
desktop still serves its files there too. The grants made back then still
permit that URL: the migration that brought the policy up to date left each of
them in place and added a twin naming the desktop that first read the policy
afterwards (see "Data-format changes" in `libs/mngr_latchkey/README.md`), so the
same share is also reachable at the new URL. Nothing mints such a grant any
more: a share approved today names its desktop, whichever workspace asked. In
**Local files** an old grant is part of its path's row, on every desktop,
because every desktop answers the old URL; removing the row, or narrowing it to
read, revokes the old grant along with this desktop's own.

A local workspace sees the same: its desktop gateway lists this computer as
the one desktop and answers every request itself, whatever the header says,
just as a remote workspace's gateway does when the header comes down to one
desktop. So workspace logic does not depend on whether the workspace is local
or remote. The
mechanism is described under "Desktops" in `libs/mngr_latchkey/README.md`.

### Permission requests on several computers

This is how requests travel for a machine that does not keep its own; for one
that does, see
[A machine that keeps its own policy and requests](#a-machine-that-keeps-its-own-policy-and-requests).

A remote workspace's agent sends its permission requests with
`X-Latchkey-Device: *`, so the request pops up in Imbue Studio on every
computer the user has running. The workspace's machine gives the request its
id before forwarding it, so every computer holds the same request, and keeps a
record of it until the user answers. Answering it on one computer dismisses it
on the others: that computer asks the machine to forget the request, and the
machine withdraws it from every connected computer through its own gateway,
which each computer's gateway reports on its stream to the app. A computer the
withdrawal did not reach drops the request when it next syncs.

If no computer is running when the agent asks, the machine keeps the request
and tells the agent so (a 503 saying the request was kept for the desktops),
and the app shows it when it next opens: at startup, when a machine appears in
discovery, and every ten minutes, the app compares its pending requests for
each remote host against that host's machine. A request the machine keeps for
this computer and the app does not have is filed on the app's own gateway
under the machine's id, against the workspace's permissions file here, and the
gateway judges it exactly as it would have live; one the app has that the
machine no longer keeps was answered on another computer and is dropped; one
the gateway refuses is dropped from the machine too, since no computer will
take it. The chat card on a computer that did not give the verdict is not told
which verdict was given, only that the request is no longer pending.

The withdrawal reaches a computer's gateway with the credentials that
computer announced to the machine, which name the workspace's host policy, so
the agent baseline grants `DELETE /permission-requests/<id>`. A policy written
before that grant existed gains it when the app next registers the host's agents
(every discovered agent is registered on each start), which also pushes the
reconciled policy to the host's machine.

## Per-agent isolation

Imbue Studio runs a single shared `latchkey gateway` subprocess for every
agent rather than one per agent. The gateway is locked down with two
latchkey 2.8.0 features:

* **Password protection.** The gateway is started with
  `LATCHKEY_GATEWAY_LISTEN_PASSWORD` set, so it rejects every request
  that does not present the same value in the
  `X-Latchkey-Gateway-Password` header. The password is derived
  deterministically from the desktop client's Latchkey encryption key:
  Imbue Studio calls `latchkey gateway create-jwt --no-validate` against a
  hard-coded sentinel path and SHA-256-hashes the resulting JWT. That
  way the password is stable across desktop-client restarts without
  Imbue Studio having to persist it in plaintext anywhere.
* **Per-agent permissions.** When an agent is created, Imbue Studio allocates an
  opaque `~/.minds/latchkey/permissions/<uuid>.json` handle and materializes it
  with the deny-by-default baseline. For a desktop-gateway workspace, Imbue Studio
  mints a permissions-override JWT pointing at that handle and injects it as
  `LATCHKEY_GATEWAY_PERMISSIONS_OVERRIDE` at `mngr create` time. For a
  VPS-gateway workspace, the environment omits that override: native requests
  use the VPS gateway's synchronized default `~/.latchkey/permissions.json`.
  Its desktop-forwarding extension holds a separate desktop-target JWT and
  replaces the override header only on requests it forwards.

  After `mngr create` returns the canonical agent id, Imbue Studio replaces
  the opaque file with a symlink pointing at
  `~/.minds/agents/<agent_id>/latchkey_permissions.json`. The agent-id
  path is the canonical location -- the desktop client's permission-grant
  flow writes to it as before -- and the gateway reads through the
  symlink to see those grants. This indirection lets Imbue Studio mint and
  inject the JWT before the agent id is known, eliminating a
  previously-fragile post-create injection step.

## Imbue Studio API access through the gateway

Imbue Studio itself exposes a small REST API on the desktop-client bare
origin (`/api/v1/...`: agent notifications, workspace view refresh,
and the WebDAV file-sharing mount). Agents reach it through the same latchkey
gateway they use for every other outbound HTTP call, via the bundled
`minds-api-proxy` extension at `/minds-api-proxy/api/v1/...`. There is
no per-agent reverse SSH tunnel for the Imbue Studio API anymore.

Authentication uses one central `MINDS_API_KEY` per `minds run`,
freshly generated in memory at startup and never handed to agents.
The `minds-api-proxy` extension reads it from the
`LATCHKEY_EXTENSION_MINDS_API_KEY` env var (published to the supervisor
by `minds run`, which restarts the supervisor on every startup so the
current key always wins) and injects `Authorization: Bearer <key>` on
every forwarded request, overwriting any header the agent supplied.
The desktop client matches the same value on the inbound side. The
key rotates per Imbue Studio startup; nothing else in the monorepo reads it
from disk, so there is no on-disk copy to keep in sync.

Three routes are *not* agent-scoped and are granted to every agent by the
baseline, because they are identical for all callers and carry no
per-workspace data: `GET /minds-api-proxy/api/schema` (the OpenAPI
description of the reachable surface), `GET
/minds-api-proxy/api/v1/timezone` (the IANA timezone of the machine the
desktop client runs on), and `GET /minds-api-proxy/api/v1/app/version`
(the newest workspace-template ref the app supports, which for a released
binary is also its own release tag). That last one is what a workspace's
`update-self` caps itself against, so it does not pull a template newer
than the app driving it. Note that this is self-imposed by the workspace,
not enforced here: nothing stops an agent that skips `resolve-target`, or
a user running `git merge` by hand. The threat model is a workspace
breaking itself by accident, not a hostile one. It is baseline-granted
rather than must-ask because update-self resolves its target from a
background worker, where a permission dialog has nobody to answer it.
Each of the three is pinned by `const` to its exact method and path, so
none of them widens to the rest of `/api/v1` -- note in particular that
the app grant pins `/app/version` and not `/app`, so it cannot widen to
whatever app state a later route hangs off that prefix.
Existing hosts pick a newly-added baseline grant up through
`reconcile_baseline_permissions`, which `register_agent_for_host` applies
whenever it registers a discovered agent -- a baseline addition alone
would otherwise only reach newly-created workspaces. A remote workspace's
gateway checks these grants against its *own* copy of the file, so a
registration that changes the file is also pushed to the workspace's
machine (see "Grants follow the same ownership" below). Reconciliation only
*adds permissions to the `latchkey-self` rule*; it never introduces a
rule, so a baseline addition shaped as a new rule reaches newly-created
host files only. Auto-registration rewrites a host's file only when
discovery says something new about the host (see below), so a permission
addition lands on the first discovery after the app restarts, or on the next
change to the host's agents, not on an arbitrary resolver change mid-run. A
host still waiting on its file is the exception: it is looked at on every
resolver change until the file is there.

Per-agent isolation comes from the latchkey gateway's permissions
file. The agent baseline grants the whole per-agent path prefix --
any method on `/minds-api-proxy/api/v1/agents/<agent_id>/...` -- but
only when `<agent_id>` is one the host has registered. Two baseline
rules produce that, and rule order matters because detent stops at the
first matching scope: `minds-api-proxy-per-agent-unauthorized` matches
the prefix for any *unregistered* agent id and resolves to an empty
permission list (an immediate reject), and the `latchkey-self` rule
behind it carries `minds-api-proxy-per-agent`, which allows the path.
Registration adds an agent id to the unauthorized *scope schema's*
`not.anyOf` list, lifting it out of the reject shortcut. It is driven off the
*discovery* stream, not agent creation, so it covers agents the
workspace creates for itself (chat, worktree, worker) as well as the
primary one Imbue Studio creates. Because discovery can see a brand-new agent
before creation has linked the host's permissions file into place, a
registration with no file to write to is retried on later resolver
changes rather than dropped. A new `/api/v1/agents/<id>/*` route
therefore needs no permissions work: the agent notifications route
(`POST .../agents/<id>/notifications`) and its read route
(`POST .../agents/<id>/notifications/read`, which a workspace's chat app
calls as the chat's agent when the chat becomes watched) and the
folder-sync state read (`GET .../agents/<id>/folder-syncs`, which any agent
of a workspace may call under its own id) are all covered by the same rule.

The same stream also *unregisters* agents: the allowlist is pinned to the
agents discovery lists on the host, in one write
(`imbue.mngr_latchkey.agent_setup.set_registered_agents_for_host`). For a
machine that keeps its own policy (see
[A machine that keeps its own policy and requests](#a-machine-that-keeps-its-own-policy-and-requests))
that write is the whole change: the list is this computer's own, nothing is
read from the machine for it, and it is carried nowhere. What follows is how
the list travels for a machine that does not. The
pin is carried to the workspace's machine like a registration: the machine's
policy is read back and adopted first, the list is pinned again on that
fresh copy, and the result is pushed (see "Per-machine credentials" below
for why the read comes first). A workspace discovery reports as not running
(stopped, starting, crashed) has no machine to open, so the carry for it is
held and goes out once it is reported running. A carry also waits for the
first snapshot of the workspace's provider taken since the app started: until
then discovery only replays what it saw when the app last ran, in which a
workspace that has stopped since still reads as running. Adding is immediate;
dropping waits. A
listing that includes a host's `system-services` agent is a complete
enumeration of the host (the criterion the resolver's last-good topology
uses), and only a complete listing can say an agent is gone; one without it
(a partial read, a stopped host) only ever adds. Even a complete listing can
be wrong once, for an agent whose record could not be read that cycle, so a
registered agent is dropped only when two consecutive complete listings, from
two different discovery snapshots, both lack it; a listing that brings it
back in between starts the count over, and a listing without the services
agent in between carries it. A host is looked at only when discovery says
something new about it (its listing changed, or a newer snapshot arrived
while a drop is pending), never on the many resolver changes discovery did
not drive, which is also what protects an agent registered outside discovery
(a permission request's file repair, `mngr latchkey register-agent`) until
discovery has twice confirmed it gone. A destroyed host that still lingers in
discovery is left alone. Without this the allowlist only ever grew -- every
chat and helper the workspace ever ran -- and since the whole policy travels
to the machine in one remote command capped at 100,000 bytes, a long-lived
remote workspace eventually could not take a sign-in or a grant at all.
Existing workspaces are cleaned up on the second complete listing after the
app starts, or, for a workspace whose policy this computer does not hold yet
(it is adopted from the machine on the first read), on the second complete
listing once the file is there.

The bug-report route (`POST .../agents/<...>/report`) is the one
exception: it sits in a rule *ahead* of the unauthorized gate, so it
works for a caller with no per-agent registration at all -- on host files
new enough to carry that rule. Reconciliation adds no rule to older ones,
where an unregistered caller's report still hits the gate.

Because the file is keyed per host, an agent on host A cannot reach the
API on behalf of an agent on host B: host A's permissions file does not
list B's agent id at all. Within a host the allowlist is shared, which
is what lets a sub-agent address its workspace's primary agent id (as
the refresh call does).

The gate runs on the *desktop* gateway only. A remote workspace's machine
enforces its own copy of the host's policy (pushed as a whole snapshot on
every edit and adopted back on every read, see
[Per-machine credentials](#per-machine-credentials)), and the copy that
crosses the wire is the policy minus the
`minds-api-proxy-per-agent-unauthorized` rule, in both directions, and
without the whitespace between its JSON tokens on the way out (the whole
policy has to fit the one remote command that carries it, and the
registered-agent list is most of it; the copy read back is written here in
the usual indented form)
(`libs/mngr_latchkey/imbue/mngr_latchkey/remote/_machine_policy.py`); the
scope schema, with its registered-agent list, travels with the rest of the
policy as before. The machine never serves a per-agent route itself: its
forwarding extension carries each one to a desktop whose gateway checks the
same gate against the same per-host policy, so a copy of the gate on the
machine rejected nothing the desktop would not, except when no desktop was
reachable, where it answered an unregistered agent with a 403 "not permitted
by the user" instead of the forwarder's 502. An agent created while every
desktop is away is now told the desktop is unreachable until one is back and
its discovery registers the agent; one created while a desktop is running is
still rejected by that desktop until its discovery registers it, which can
take up to one discovery poll.

The gateway's *default* permissions config
(`~/.minds/latchkey_default_permissions.json`) is materialized with
empty `rules` too, so any request that somehow bypasses the JWT
mechanism still sees a deny-all gateway -- the implicit `allow all`
that latchkey applies when the file is missing must never be observable
by an agent.

`LATCHKEY_DIRECTORY` -- where credentials live -- is shared across all agents
on the same machine, and *only* those: the user's computer keeps one store for
its local workspaces, and each remote workspace's VPS has one of its own (see
[Per-machine credentials](#per-machine-credentials) below).

## Running commands on the user's computer

An agent in an approved workspace can run a command on one of the user's
computers, as the user, through `POST /api/v1/remote-execution/<device_id>?program=<program>`
(reached as `/minds-api-proxy/api/v1/remote-execution/<device_id>?program=<program>`
through the gateway, with `X-Latchkey-Device` naming the same device). It is the most
dangerous grant a workspace can hold, so three gates stand in front of it, and
every one has to be open:

1. **This device's switch.** Settings > This computer, "Allow agents to run
   commands on this computer": an install-keyed setting in `config.toml`, off
   by default, never synced to the account, so enabling it on one device never
   enables it on another. Turning it on opens a warning the user has to
   acknowledge before anything is written; turning it off writes at once and
   leaves every grant in place, inert.
2. **A per-workspace grant of its own kind.** The agent files a
   `remote-execution` request addressed to one device, for any command
   (payload `{}`) or for one program (payload `{"program": "..."}`: a bare
   name such as `rsync`, or a `~`-rooted or absolute path the agent already
   knows, such as a script it wrote through file sharing), and the user
   approves it in the request popup, whose dialog carries the warning and
   offers no Approve while the switch is off. For a program the dialog shows
   the file it resolves to on this computer right now, through the user's
   login-shell PATH, or that it is not there yet (approving anyway is fine; the
   grant admits it once it exists); a shell or language runtime gets the
   any-command warning. The gateway mints one permission,
   `remote-execution-<device id>` or `remote-execution-<device id>:<program>`,
   under the `latchkey-self` rule, pinned by a `const` path to that one
   device's route and, for a program, to the URL's `program` query parameter
   (detent's `queryParams`), so the restriction holds before the request
   reaches the desktop. The program rides the URL rather than the body
   because the gateway checks an extension route against its URL, method and
   headers alone and never reads the body. The permission lives nowhere else: not in the services
   catalog (so no `any` switch reaches it), not in the cross-workspace verb
   file (so no "all workspaces" grant reaches it), and not in the agent
   baseline.
3. **The route re-reads the switch on every call**, refuses a request naming
   any other device (404), and refuses the browser session cookie outright:
   the gateway bearer and the same-machine socket are the only ways in.

The URL names the program (`?program=bash`, percent-encoded; given exactly
once, in the grant grammar) and the body the rest of the argv (`{"args":
["-lc", "..."], "cwd"?, "timeout_seconds"?}`); the program is resolved on the
user's login-shell PATH when bare and expanded when `~`-rooted. The answer is
an `application/x-ndjson` stream of one JSON object per line: `stdout` and `stderr` lines as they arrive, a
`keepalive` while the command is silent, and one final `exit` line. Nothing
is capped but time; a dropped connection, the timeout, or the desktop shutting
down kills the command and everything it spawned. Every command leaves a
`command_started` and a `command_finished` record under
`<data_dir>/events/remote_execution/events.jsonl` (what ran and how it ended,
never its output).

The workspace's Permissions tab in Settings lists the grants under **This
computer**, one row per device and one per program, and can only turn them
off: granting goes through the request flow alone. The design is `specs/remote-execution/spec.md`.

## Cross-workspace management API permissions

Imbue Studio exposes a cross-workspace management API (`/api/v1/workspaces/...`)
that lets an agent in one workspace act on *other* workspaces -- listing,
reading detail/version/size/backup catalog and the cloud connections a
workspace can be created on, creating, destroying, starting/stopping,
exporting backups and updating the backup service, establishing SSH access, updating settings,
saving a workspace's keyboard-shortcut changes to its account, and recovering
(health check / restart, and a machine resize, which ends in a restart). It is
reached through the same `minds-api-proxy` extension and gated by a single
`minds-workspaces` detent scope with one named permission per verb
(`minds-workspaces-read`, `-create`, `-destroy`, `-lifecycle`,
`-backups-export`, `-backups-manage`, `-ssh`, `-update`,
`-account-settings`, `-recover`). Nothing is
pre-granted, so an agent's first cross-workspace call gets a 403 until the
user approves; the scope and verb schemas are not part of the agent baseline
at all -- they arrive, fully self-described, with the grant (see below).

`minds-workspaces-backups-manage` covers the update of a workspace's backup service and the
cancel of a waiting update or restore, and nothing else. Its path still matches the routes that turn backups on or off,
choose where they go and toggle backup verification, so that a
request for one of those reaches the API and is answered `409` with the reason: those
are done in Imbue Studio's window, by the user, and no grant makes them available to an
agent.

This surface has its own permission-request type, distinct from the
`predefined` (service-catalog) and `file-sharing` types: an agent POSTs
`type=workspace` to the gateway's `permission-requests` extension with the
verbs it wants and -- for the verbs that act on a specific workspace -- the
`target_workspace_id` it wants to act on. The desktop client surfaces a
dialog with a checkbox per verb plus, when the request names a target
workspace, an all-vs-selected choice.

The verbs split on a **target axis**:

* `read` and `create` are all-or-nothing: a grant applies to every
  workspace (listing does not leak per-target data, and create takes no
  target).
* `destroy`, `lifecycle`, `backups-export`, `backups-manage`, `ssh`,
  `update`, `account-settings`, and `recover` are *target-scoped*.
  A "selected" grant for one of these verbs mints a **uniquely-named
  per-target permission schema** (`minds-workspaces-<verb>-<target_id>`)
  whose path pins that single workspace; an "all workspaces" grant uses
  the broad schema keyed by the plain verb name (with a `[^/]+` id
  wildcard). Because each selected target is a distinct schema name,
  successive grants *accumulate* targets through the gateway's ordinary
  schema-by-name merge -- the same mechanism file-sharing uses for
  per-path schemas -- with no `anyOf` and no special merge logic.

The grant is applied exactly like file-sharing: the agent's request carries
a precomputed `effect` (a self-contained patch of the scope schema + the
verb schemas + the grant rule, computed in `permission_requests.mjs`'s
`computeWorkspaceEffect`), and the desktop client approves it via
`POST /permission-requests/approve/<id>`, which splices the effect into the
requesting agent's per-host `latchkey_permissions.json` (reached through its
opaque handle) and drops the pending record. The approve call sends an
override body (`{permissions, target_workspace_id}`) so the gateway
recomputes the effect from the user's dialog choices (the verb subset they
ticked and the all-vs-selected target). The scope schema is emitted on every
effect and merged by name, so a host file that has never seen the scope gets
it with the first grant -- no baseline entry or startup migration required.
The Python `mngr_latchkey.workspace_permissions` module holds only the
dialog-facing verb metadata; the schema construction lives in the gateway
extension.

## Service catalog

The catalog of latchkey services (display name + scope schema + the
permission schemas the dialog offers) lives alongside the latchkey
gateway extension at
[`libs/mngr_latchkey/imbue/mngr_latchkey/extensions/services.json`](../../../libs/mngr_latchkey/imbue/mngr_latchkey/extensions/services.json)
and is read directly at desktop-client runtime by
`imbue.mngr_latchkey.services_catalog.ServicesCatalog`. Each service maps
to a *list* of scope entries (a single service may expose more than one
detent scope).
Each entry has the shape:

* `scope` -- the detent scope schema the service owns; used as the rule
  key in `latchkey_permissions.json` and as the value the agent puts
  in its permission request's `scope` field.
* `display_name` -- human-readable label for the *scope*, shown in the
  dialog header (`GitHub (REST API)`).
* `service_display_name` -- label for the whole service (`GitHub`), for
  surfaces that name a connection rather than one of its scopes. Present
  only where it differs from `display_name`.
* `permissions` -- granular detent permission schemas the dialog offers
  as switches. The catch-all ``any`` schema is added client-side as an
  available option (the gateway file does not list it) at the head of
  this list, and the dialog and the Permissions tab offer it first, in
  the Full access group; it is never preselected, but the user can opt
  into it explicitly. A permission marked `is_implicit` is the opposite kind of
  thing: a protocol handshake (an MCP service's `*-mcp-session`, Fastmail's
  JMAP `fastmail-session` and DAV `fastmail-dav-discover`) that every
  client needs before it can use anything else, and that grants no content
  on its own. It is never offered as a switch. Instead every grant written
  under the scope -- by the dialog or by a Permissions tab toggle --
  carries it whenever anything else is granted, and drops it with the last
  chosen permission. Both surfaces say so behind an information icon beside
  the scope's permissions (its tooltip quotes the catalog's description of
  the handshake), so the user can find out what the grant includes without
  being shown a switch that cannot be turned off on its own.

The Imbue Studio desktop client caches the response in-process on first access
so each request renders without re-fetching. To add a new builtin
service, edit `services.json` in the gateway extension package (see its
README); those schemas must already exist in detent.

## Additional (custom) services

Beyond detent's builtin catalog, Imbue Studio ships a small hardcoded list of
*additional* services in
[`libs/mngr_latchkey/imbue/mngr_latchkey/additional_services.json`](../../../libs/mngr_latchkey/imbue/mngr_latchkey/additional_services.json).
Their catalog entries are folded into `services.json` by that package's
generator, so the dialog and the gateway extensions treat them exactly like a
builtin service. These are third-party services Imbue Studio supports itself, using
three latchkey features:

* **Registration.** Imbue Studio writes each additional service into the
  `registeredServices` block of latchkey's own `config.json` -- the same
  place `latchkey services register` would -- so latchkey can match the
  service's domain and inject the user's stored credentials for it. Every
  gateway that serves Imbue Studio agents gets this: the desktop one (at
  `Latchkey.initialize()` and again at each gateway spawn) and each
  VPS-resident one (during remote provisioning, before its gateway starts).
  A VPS needs it as much as the desktop does -- the credentials
  synchronized to it are unusable by a gateway that cannot resolve a
  request to the service in the first place. Writing the config rather than
  shelling out to the CLI also means a definition that changes in a later
  release reaches installs that already carry the old one; `services
  register` refuses a name that already exists.
* **Browser sign-in (optional).** A service may name a login URL and one of
  latchkey's generic login flows, which is what `latchkey auth browser`
  then runs for it. `claude.ai` uses the `cookie-capture` flow: latchkey
  opens the claude.ai login page and stores the `sessionKey` session cookie
  as the credentials.
* **Self-shipped detent schemas, inlined into every permissions file.** A
  custom scope is not one of detent's builtin schemas, so each additional
  service ships its own scope schema (matching the service domain) plus a
  permission schema. Those schemas are written into every host's
  `latchkey_permissions.json` -- new files get them from the agent baseline,
  and existing files pick up changes the next time an agent is registered on
  the host. Granting an additional-service scope is then a plain rule write
  against a file that already defines the scope. Keeping them in one shared
  file that host files pull in through detent's
  [`include`](https://github.com/imbue-ai/detent) directive does not work here:
  detent resolves a bare include relative to the referencing file's own
  directory, and a host's permissions file is read through several of them
  (its canonical `hosts/<host_id>/` path, the opaque handle a desktop
  workspace's JWT names, and `~/.latchkey/permissions.json` on a VPS), so the
  shared file would have to be copied next to each -- and an include that fails
  to resolve fails the whole permission check for that host.

Additional services are merged into the same catalog the dialog reads, so
they appear and are granted exactly like builtin ones. The seed entry is
`claude.ai`, which exposes a single `everything` permission (full access
to the `claude.ai` domain) and signs in through the browser like any other
service. An additional service that ships without a browser sign-in is
authenticated by hand instead, with `latchkey auth set <name> -H "..."`;
either way, granting the permission and supplying credentials are
independent steps.

## Per-machine credentials

Credentials belong to the machine that uses them. The user's computer keeps one
latchkey store, shared by every local workspace; each remote workspace's VPS
keeps its own, and is the only holder of its own refresh tokens -- which is what
lets it renew them while the user's computer is offline, without two machines
racing to rotate the same one.

Changes travel as operations, made at the moment the user asks for them:
connecting a service signs in here (the browser and the shared session are
here) and then hands the credential to the machine, with the registration of a
custom service ahead of it; disconnecting clears it on the machine, because
that is where it is, and takes a custom service's registration with its last
account.

Every change is carried **synchronously**, by the app itself: it loads mngr's
provider set in-process, opens the workspace's outer host (its VPS) and hands
the machine the change in a single remote command, blocking the click that
asked for it until the machine has taken it (`desktop_client/latchkey/`:
`machine_access.py` opens the door, `machine_operations.py` is what goes
through it). Nothing is queued and nothing is applied later, so what the UI
shows afterwards is what the machine holds -- and a change the machine will
not take is reported where the user clicked, immediately, rather than as a
notification about a click they have long since forgotten.

The provider set is loaded lazily and kept across operations; loading it
imports every installed provider plugin, so it is started on a background
thread at startup and the first Permissions tab open normally finds it done.
What is kept is dropped and reloaded whenever mngr's settings change on disk,
because the app writes them itself: signing an account in registers a provider
instance for it, and a set loaded before that would know the provider only as a
name, leaving every machine operation on that account's workspaces failing
until the app restarted.

Those settings are the whole `mngr` CLI's, but the plugins are only the ones
this app ships, so a `[providers.<name>]` block naming a backend it has no
plugin for is skipped with a warning rather than failing the load. Every
workspace on a provider the app does ship keeps its machine; only a workspace
on the skipped provider reports its machine unreachable, and it says which
backend is missing. A malformed value inside a block whose backend *is*
installed is still fatal, because that block is one the app would otherwise
use.

The desktop keeps each remote machine's credentials in that host's *machine
store* (`~/.minds/latchkey/mngr_latchkey/hosts/<host_id>/`), a
`LATCHKEY_DIRECTORY` of its own that shares this computer's browser session and
encryption key and keeps a config of its own: this computer's settings, with
the custom services registered on that machine in place of the ones on this
computer's own. Everything the app does on a workspace's behalf -- listing its
connections, signing in, entering credentials, signing out -- goes through the
store belonging to *that machine*
(`desktop_client/latchkey/machine_latchkey.py` decides which one that is), so a
sign-in for one machine never turns up in another's connectors, and everything
that offers or connects services on a machine reads the catalog derived from
that store, so a custom service created on one machine is never offered on
another. What ships to a VPS is re-encrypted with that machine's own key on the
way out.

Two consequences the UI makes visible:

* **Connecting a service is per machine.** A service connected on this computer
  is not connected for a remote workspace: its Permissions tab offers it under
  Add connection, and connecting it there runs the sign-in for that machine.
  The browser still opens here (there is nothing to open on a VPS). A first
  sign-in to the service runs the way the permission dialog's does (see
  [Signing in](#signing-in): the user's own browser when the service supports
  it, otherwise the browser latchkey controls), so it is usually a consent
  click rather than a full login; a further account to a service the machine
  already has one for is signed in where a different account can be picked:
  the user's own browser for Google, which asks which account to use, and
  latchkey's ephemeral browser for everything else.
* **Sign out reaches as far as the credential is shared.** Disconnecting an
  account from a workspace's Permissions tab clears the credential of the store
  *that machine* reads and strips *that machine's* now-inert grants. A remote
  machine holds its own, so the same account keeps working everywhere else; this
  computer's store is shared by every local machine, so signing out from one of
  those signs out of all of them. The tab says which of the two it is before it
  asks to confirm. A custom service whose last account this was is deregistered
  from the same machine with it.

A workspace whose gateway has not been provisioned yet has no machine of its own
to speak of, so it is answered from this computer's store until it has one.

Grants follow the same ownership, and travel the same way. A machine's
`~/.latchkey/permissions.json` is the policy it enforces, and every permission
edit made here is pushed to the machine as a full snapshot of the host's
canonical file. The permission dialog's Approve is a sequence of operations
(see [End-to-end flow](#end-to-end-flow), step 6), and the credential, the
grant and [the service's route](#an-agent-asking-for-a-proxy) each travel on
their own: the credential alone, the grant as a plain snapshot, and the route
as a snapshot with the desktop egress rules. A step that fails leaves the
earlier ones in force and the request pending. A toggle, a
revoke, a sign-out cleanup, and the grants that go through the gateway's own
approve endpoint (cross-workspace access, file sharing, accounts, remote
execution) each push a plain snapshot too. A machine that will not take one fails
the action that asked for it -- because it is not a grant until the gateway the
agent talks to can act on it: the toggle stays where it was with the reason
beside it, and the dialog's Approve of a service permission reports FAILED and
leaves its request pending for a retry. A grant through the gateway's approve
endpoint cannot be retried, since the gateway consumed the pending record when
it approved, so the request is ended instead: the agent gets a denial saying
the approval did not reach its workspace and to ask again, and the dialog says
so and offers Close.

**Reading is symmetrical.** Opening (or refreshing) a remote workspace's
Permissions tab reads that machine first -- its credential store, re-encrypted
for this computer, and the policy its gateway is enforcing, both in one remote
command -- so the pane shows what its agents actually have rather than what
this computer last wrote toward it. A machine that cannot be reached shows as
"permissions can't be loaded", never as a stale answer presented as current.

The two halves reconcile differently on that read, because they are owned
differently. The **credentials are the machine's**: only it can rotate the
tokens it holds, so what it reports is adopted, and this computer's copy goes
back to matching it (which is also how a second computer sees an account the
first one connected). The **policy is the machine's too**, for a different
reason: the user may have several computers, and any of them can push a grant,
so a computer that treated its own copy as the truth would revert what another
one granted every time the tab was opened. The machine's answer is therefore
adopted here as well, and the copy here is a cache -- which is also what walks
back an edit whose push failed, with no separate error reconcile. That is only
safe because the copy here is never edited *without* being pushed in the same
breath, and never pushed on trust that it is still the machine's: a push the
machine finds was made from another policy than it holds is refused whole, and
fails the action that asked for it. Most writers make that a formality by
reading the machine first in that same breath: the tab's writes that are more
than one edit of the policy (connecting or signing out of a service, sharing a
path), the request grants (the grant dispatch reads it before the handler
runs), and the discovery-driven ones (an agent registration, the baseline
reconciliation that rides along with it) from a background thread, coalesced
per host, since the resolver callback they run in must not block -- that thread
reads the machine, pins the registered agents again on what it read, and pushes
the result. An edit that could not be pushed is discarded by the next read
rather than carried over later, so a writer that cannot push has to say so; a
machine that cannot be read fails the edit before anything is pushed, since a
snapshot of a copy that may lag the machine would erase what another of the
user's computers granted since.

**A click in the tab does not pay for a second read.** The tab read the
machine when it opened, so a write that is one edit of the policy -- a
permission toggle, a Local files or Other workspaces toggle, a route, a
revoke -- is made on the copy as it stands and pushed *on a condition*
(`MachineOperator.carry_policy_edit`). Every push of a policy is conditional,
whoever makes it: it hands back the fingerprint the machine gave of its policy
when this computer last read it or pushed to it. The fingerprint is the
machine's own -- one SHA-256 over its policy file, its desktop egress rules
file and the policy's format stamp, computed there and answered by every read
and every push -- and `mngr_latchkey` keeps it in a record beside this
computer's copies, so nothing in the app handles one. The machine compares it
with what it holds before it installs anything. One round trip instead of two.
A machine that holds anything else -- another of the user's computers pushed a
grant since -- installs nothing; it is then read, which puts its policy over
the copy here, and the edit is made again on what was read and pushed. The
read is only skipped while the copy here is still what it was when the machine
gave that fingerprint: a copy the machine was never read for, that carries an
edit whose push failed, or that anything else wrote since, is read first like
everyone else's. So is the copy of a machine whose installed package gives no
fingerprint, until a provisioning pass from this build has replaced that
package.

The one write that read makes *toward* the machine is the seed: a machine with
no policy at all permits everything, so it is handed this computer's copy
instead of being left open. Provisioning seeds it too, before any of this: the
pass that stands the gateway up writes the host's policy (or the deny-all
default) alongside it rather than waiting for someone to open the tab.

**A machine whose doorway names an operation is changed through it.** The
doorway's answer to a read names the operations it serves, and this computer
keeps them beside the fingerprint. The front end then sends such a machine's
credentials, registrations and third-party grants to its doorway, and the
functions that would push one of them refuse to (the error names the
operation), so a mistake in that choice fails where it is made. To a machine
whose doorway names those operations and not `policy.route`, three writes
still go by this computer's own path, each on the condition of the
fingerprint: a grant for a computer's own feature or for the Studio API, a
service's route, and the list of a workspace's agents. This computer keeps its
copy of such a machine's policy for them, because its own gateway checks what
the machine forwards against the copy. No doorway this build installs is such
a one: each names `policy.route`, its machine keeps a policy of its own, and
every push of a policy or of the rules to it is refused the same way (see
[A machine that keeps its own policy and requests](#a-machine-that-keeps-its-own-policy-and-requests)).

### A machine set up by a newer Imbue Studio

A user can run Imbue Studio on two computers at different versions, and the
newer one may install software on a workspace's machine that the older one
cannot drive (a newer *generation*; see "Machine generations" in
`libs/mngr_latchkey/README.md`).
The older Imbue Studio recognises such a machine and leaves it alone: it
installs nothing there and sends it no command. The workspace still opens, its
chats work, and its agents keep reaching third-party services through the
machine. What stops on that computer is managing the machine:

* **The Permissions tab** shows "This workspace's machine was set up by a newer
  Imbue Studio. Update Imbue Studio to manage its permissions here." with the
  button that updates the app, and none of this computer's own connections. A
  change made from the tab is refused with the same sentence.
* **A permission request** that was already waiting on this computer when the
  machine became newer stays pending. Approving or denying it shows the same
  sentence and sends nothing; the request is answered from a computer that has
  been updated. Its dialog offers no account of this computer's, because the
  machine's accounts cannot be read from here.
* **New permission requests** from that workspace do not reach this computer,
  which the machine no longer counts among the connected ones, and this
  computer's [device features](#desktops) are not offered to the workspace.
* **A new agent** added to the workspace from this computer is not registered
  on the machine. That is logged as a warning, once.

Updating Imbue Studio on that computer puts everything back: the next time it
starts, it provisions the machine and the record that the machine was newer is
dropped.

## Permissions tab (per workspace)

A workspace's **Permissions** tab is a page of Settings: open Settings from
the titlebar's gear, choose **Workspace & apps**, pick the workspace, and
choose **Permissions**. The gear carries a dot while the workspace's agents
wait on a request, and then opens straight onto it. It is where connectors and
grants live, and the only place they live: each machine holds its own
credentials, so there is nothing an app-level page could say about them that
would be true of every machine at once. It owns both halves for one machine --
which accounts it is connected to, and what its agents may reach with them. It renders every permission that machine's
host file can carry as a toggle, so the file is editable without going
back through a request.

Nested under the Permissions entry of Settings' left rail, the nav has one
entry per **connection** -- a (service, account) pair
that either has stored credentials or still appears in the host's rules,
so a grant left behind by a disconnected account is never invisible --
plus **Add connection** (which also holds the [experimental
connectors](#experimental-connectors)), **Local files** (the
`minds-file-server-*` shared-path grants) and **Other workspaces** (the
`minds-workspaces-*` verbs). After them comes **Client permissions**, which
is not a latchkey grant at all: it holds this computer's own decisions about
which of its capabilities the workspace's pages may use (the microphone, in
phase 1), kept per install and never pushed to the machine, so it renders
even when the gateway cannot be reached. In Imbue Studio on the web it holds
the account's decisions instead, kept at Imbue Cloud so a remembered answer
holds in every browser the account signs in to; a workspace someone else
shared with you shows its own on its About page in Settings. How a decision is asked for and
changed is in [desktop-app.md](./desktop-app.md#immersive-mode); the design
is `specs/workspace-microphone-permission/spec.md`. The nav ends with
**Cloud connectors**, which is no latchkey grant either: one switch for
whether the workspace's agents load the connectors of the Claude or ChatGPT
account each runs on (claude.ai connectors, ChatGPT apps), which reach
services outside the permissions granted here. The workspace keeps the
setting and serves it through its own routes, so this section too renders
when the gateway cannot be reached (see
[desktop-app.md](./desktop-app.md#app-shell)). A "Waiting on you" strip
leads the pane when this workspace's agents have pending requests; each row
opens the review popup on that request.

Four properties are worth knowing:

* **A flip is one operation, answered with the snapshot it left -- once the
  machine has taken it.** The pane is drawn from the machine's snapshot and
  catalog (see [The owner's operations](#the-owners-operations)), and adopts
  the snapshot each write answers, so it shows what was stored rather than
  what it hoped for. Every write blocks on the workspace's own machine, so
  the pane locks while one is in flight: the control that was clicked shows a
  spinner and every other action grays out. The client sends only the
  permission it flipped and its new state (`policy/toggle`, or
  `device-grants/set-own-permission` for a permission of a computer's own
  feature); the machine's side reads the policy, recomputes the affected
  rule's *complete* permission set, and writes that -- never a diff. (The
  one flip that is not a `policy/toggle` is a switch turned off under
  Everything (unrestricted), below.)
  Recomputing there is what keeps a buggy or hostile client from clobbering
  the baseline permissions that share the `latchkey-self` rule with the
  toggleable ones, and what keeps two clients that turn two permissions from
  undoing each other. A refused write leaves the screen exactly as it was,
  with the reason beside the row. Turning a connector rule's last permission
  off deletes the rule rather than leaving an empty one behind.

* **Everything (unrestricted) turns every switch of its scope on.** It is
  the scope's `any` permission, the first switch under **Full access**. While
  the account holds it, each of the scope's other switches reads as on,
  whether or not the policy holds that permission beside it; nothing more is
  stored for that. Turning it off takes `any` away alone, so the switches go
  back to what the policy holds. Turning one of the other switches off while
  it is on replaces what the account holds for the scope with every other
  permission the scope offers (`policy/grant`, which sets the whole set in
  one write), and `any` is no longer among them. Where the scope offers no
  other permission, `any` and that permission are turned off instead. A grant
  needs a stored credential, so on an account that is no longer connected the
  other switches cannot be turned off while Everything (unrestricted) is on;
  it can still be turned off itself.

* **Add connection connects a service two ways**, because latchkey does:
  the browser sign-in for the services that have one, and -- for AWS,
  Coolify and the like -- a form with one input per value the service's
  own `setCredentialsExample` asks for, stored by running that command
  (see [Manual credential entry](#manual-credential-entry)). The catalog
  says which of the two each service takes (`sign_in`), so the pane never
  offers a sign-in that cannot happen. Either way the new account arrives with
  nothing granted.

  A service that signs in through a browser and takes typed values too -- a
  token, for nearly every one -- carries both, under the rule the approval
  dialog follows: the catalog names fields for it beside
  `is_browser_supported`. Its button still signs in. A small arrow ahead of
  the button, in both lists, opens the form under the row, headed "Advanced:
  connect with a token" and submitted with **Connect with this token** (or
  **Add account with this token**), which sends `credentials/add` as the
  form of a service with no sign-in does. Another account of the service also
  asks for an account name, since a token cannot say whose it is the way a
  sign-in does. One row's form is open at a time, and nothing shuts or
  submits it while the row's sign-in runs; a sign-in that connects the
  service puts the form away.

  GitHub's arrow leads to one more way, ahead of the token and wherever the
  row's button signs in: "Advanced: connect with the Imbue Studio GitHub
  app", with what that means and a **Connect with the GitHub app** (or
  **Add account with the GitHub app**) button, which runs the sign-in
  through [the GitHub app](#the-github-app). The row's own button says a
  sign-in is running and offers to cancel it, whichever of the two was
  started, and still creates a token when it is the one pressed.

* **Revoke all and Sign out are different, but both are this workspace's.**
  *Revoke all*, in a connection's heading, drops that account's grants and
  leaves the account connected -- so re-granting later is a click rather than a
  fresh sign-in. *Sign out*, at the foot of the panel, clears the stored
  credential itself, so this workspace's grants for it -- which would otherwise
  have nothing behind them -- are stripped too. Revoke all never reaches past
  this workspace; sign out reaches as far as that credential is shared (this
  workspace alone when it holds its own, every workspace on this computer when it
  reads the desktop's store), and its copy says which. Sign out asks first,
  naming the service and account.

  Nothing else removes a credential from a machine. A machine only ever holds
  what was connected for it, so an account with no grants is not something that
  leaked there and needs cleaning up -- it is one the user connected and has not
  signed out of. An account with leftover
  grants but no stored credential offers no Sign out -- there is nothing
  left to clear -- and its toggles can be turned off but not on, since
  turning one on would grant something with no credentials behind it. The
  toggles that Everything (unrestricted) covers cannot be turned off there
  either while it is on, as said above.

A connector's implicit permissions (see [Service catalog](#service-catalog))
have no toggle. An information icon beside the connection's intro (or beside
each scope's heading, for a service with several) carries the note saying
what every grant under the scope includes. Every connector write recomputes
them with the rest of the rule: turning any permission on puts the handshake
in, turning the last one off takes it out with the rule, and a rule written
before the handshake was implied picks it up on its first flip.

Re-enabling a `latchkey-self` toggle needs the permission's schema
definition to still be in the host file -- detent fails the whole check on
a reference it cannot resolve. Revoking leaves the definition there
precisely so the row can be turned back on. A grant whose definition has
gone can still be turned off, but not back on: only the agent asking again
brings it back.

The pane loads independently of the workspace's other Settings pages. A
latchkey gateway that cannot be reached shows as "permissions can't be loaded"
rather than an empty, misleading "nothing granted", and does not take Sharing
or the workspace's other settings down with it.

For a workspace on this computer, the pane also says when this computer's
gateway is not running: its doorway answers the pane (the owner side), and
its status says the agent listener is not serving and why. The notice sits
above the pane, which still reads and changes the permissions, gives one
sentence for the reason, and offers to restart Imbue Studio.

### Experimental connectors

Latchkey only builds in services that talk to a documented, public API. A
service reached through an undocumented one -- a website's own session, a
mobile app's private endpoints -- ships as a [latchkey
plugin](https://github.com/imbue-ai/latchkey/blob/main/docs/plugins.md)
instead. Imbue Studio installs the plugins it pins (Garmin Connect, Spotify
and Strava) everywhere its gateways run -- into this computer's latchkey
directory as the app starts, and onto every remote workspace's machine as it is
provisioned -- so every workspace sees the same set, and offers their services
as **experimental connectors**: at the foot of Add connection, under their own
heading and a brief "Use at your own risk" warning whose "See more" says why,
each with a Connect button like any other service and the service's logo where
one ships (Spotify and Strava; Garmin Connect falls back to the plain glyph). One
is connected and granted the same way as a built-in service; its only permission
is full access to the host its API lives on, as for a [custom
service](#additional-custom-services). A connected one is listed in the left
nav like any connection, and its panel heading carries an "Experimental"
label. A permission request for one says "This is an experimental connector.
Use at your own risk." under the dialog's header, with the same "See more".
Pressing it opens the reason under the warning, and pressing it again puts it
away: the service can stop working without notice and, in the extreme case,
might suspend the account.

There is nothing to install or remove: which connectors exist is a property of
the build. A plugin Imbue Studio does not pin is not offered.

A plugin is downloaded from GitHub the first time a build that pins it starts
(and a remote workspace's machine is provisioned). One that cannot be
downloaded then -- no connection, its repository gone -- is skipped without
holding anything else up: every other service works as usual, and the
connector is still listed, but connecting it fails until a later start (for a
remote workspace, a later provisioning of its machine) installs the plugin.

Connecting an account of a connector's service for a remote workspace relies
on latchkey's `auth re-encrypt`, which carries every credential between this
computer and a remote machine, and which carries the credential types a plugin
defines from latchkey 3.22.1 on. Imbue Studio bundles a newer release.

The plugins themselves are described under "Latchkey plugins" in
`libs/mngr_latchkey/README.md`.

### Proxy through my desktop

Some services refuse requests that come from the datacenter IP ranges a remote
workspace's machine sits in. Each connection panel of a remote workspace
therefore has a **Proxy through my desktop** setting, which says where the
requests the workspace makes to that service leave from. The mechanism is
described under "Desktop egress" in `libs/mngr_latchkey/README.md`.

What the setting holds is a **route**: an ordered list of places for the
workspace's machine to try. A place is one of the user's computers, named by
its device id, or `self`, the workspace's own machine, which can only come
last. Every computer on a route is named: no place stands for whichever
computer happens to be connected.

| Route | Meaning |
|---|---|
| `[self]` | Requests leave from the workspace's own machine. The default. |
| `[host-3f9c]` | One computer sends them. |
| `[host-3f9c, host-81d2]` | One computer, then another. |
| `[host-3f9c, self]` | One computer, then the workspace's own machine. |

A computer has to be running Imbue Studio and be connected to the workspace
for requests to leave through it. A route that does not end at the workspace's
own machine fails the request when none of its computers is.

Trying the places of a route in order is the work of the machine's curl
router (see "The rules file" in `libs/mngr_latchkey/README.md`). It sends a
request to the first place on the route that is there to take it: a computer
that the machine has heard from in the last three minutes, or the workspace's
own machine. The request is sent once, so a failure at the computer it went to
is a failed request rather than a reason to try the next place.

The row draws the route as a switch with three states:

* **Off** is `[self]`.
* **On** is this computer alone: the route whose one place is this computer's
  device id. Flipping the switch moves between these two, so turning it on
  sets the route to this computer alone, whatever it was before.
* **Custom** is any other route: one through another computer, through
  several, or one that falls back to the workspace's own machine. The switch
  reads as on, marked *Custom*, with the route spelled out beside it; flipping
  it off returns to `[self]`.

Because on means this computer, one route reads differently from different
computers. A route through a single computer is on there and custom on every
other.

An **Adjust** link under the switch opens the route itself: the places in
order, each of which can be moved earlier, moved later or removed, and an
**Add** menu for the ones not yet on it. The menu offers:

* this computer;
* the other computers this workspace's routes already name, for any service.
  They are shown by device id, because Imbue Studio has no names for them;
* the workspace's own machine, which always stays last.

Nothing is written until **Save**.

Imbue Studio has no list of the user's computers, so the editor adds a computer
to a route only from Imbue Studio on that computer, where it is "this
computer". Once a route of the workspace names it, every one of the user's
computers offers it in the menu and can reorder or remove it. Approving [an
agent's request for a proxy](#an-agent-asking-for-a-proxy) follows the same
rule: the computer it puts on the route is the one the request is approved on.

The setting is per service and per machine:

* Per service: it is drawn in every account panel of the service and has the
  same value in each, because the machine routes requests by the service
  latchkey matched them to, not by account.
* Per machine: the route is the workspace's machine's, not any one computer's.
  Each computer reads it from the machine when the Permissions tab is opened,
  and shows and edits what it read then. So all of the user's computers show
  the same route, even where their switches draw it differently.

The setting is offered only when both of these hold. When either of them does
not, the row is not drawn at all.

1. Imbue Studio knows this computer's device id.
2. The workspace has a machine of its own, meaning a machine encryption key is
   recorded for its host on this computer. A workspace that runs on this
   computer already sends its requests from here.

Every catalog service can be given a route, so the setting does not depend on
the service.

The route shown is the one the machine's snapshot answers (`routes`). For a
machine with no doorway that is this computer's copy of the machine's rules
file (`hosts/<host_id>/proxyRules.json`), which is keyed by latchkey service
name and brought up to date from the machine whenever the tab is opened. A service
the file does not name is at `[self]`, and `[self]` is never written to the
file. A missing copy, or one that cannot be parsed, reads as every service
being at `[self]`.

The computers the Add menu offers come from the same routes: this computer,
then every other device id that a route of any service names. The machine is
not asked which computers it knows.

A change posts `{ "service", "route" }` to `policy/route`, and the backend
does the following (`apply_desktop_egress_route` in
`latchkey/permission_toggles.py`). A route that is not one (a place named
twice, `self` anywhere but last) is refused with `INVALID_ROUTE`:

1. It puts the service's new route in place of its old one among the routes
   in this computer's copy of the rules file, and brings the device-gated
   grants in the host's permissions file in line with every one of those
   routes, through the gateway's `permissions` extension
   (`plan_desktop_egress_grant_changes`). Each such grant names exactly one
   computer's device id. A route needs one grant per scope of its service for
   each computer it names. The grants the file lacks are written, and the
   grants no route needs any more are deleted. A grant on a scope of no
   service this computer's catalog knows is left alone, because it may belong
   to a service that only another of the user's computers has registered. So
   the rules file is the record of what the user chose, and the grants are
   never edited by themselves.
2. It writes those routes to this computer's copy of the rules file.
3. It pushes the permissions file and the rules file to the machine in one
   round trip, on the condition that the machine still holds the policy and
   rules this computer last saw it hold (`MachineOperator.carry_policy_edit`;
   see [Per-machine credentials](#per-machine-credentials)). A machine that
   holds anything else installs nothing: it is read, and steps 1 to 3 run
   again on what was read. The answer is the snapshot, or null for a machine
   whose doorway answers its own.

The change is refused before any of this when this computer's copy of the
rules file is there but cannot be read or parsed, because the other services'
routes are rebuilt from it. It is also refused when the new route names a computer and the
setting is not offered for the workspace.

A computer forwards a routed request only under a grant that names it. The
permissions file is shared between every computer the user connects to the
machine from, so each grant is gated on one device id, and no grant applies to
whichever computer happens to be connected. That is why a route names its
computers one by one. A computer that no route names holds no grant, and
refuses a routed request that reaches it.

Workspaces set up before routes had an on/off toggle per computer. Their rules
file names no computers: it holds a bare `true` for each service that was
turned on. Such a service reads as a route through the computers that had
turned it on, which are the ones that hold a grant on every scope of the
service, in the order the permissions file lists them
(`resolve_desktop_egress_routes`). It reads as `[self]` when no computer does.
So the switch shows on at a computer that was the only one with the toggle on,
and custom wherever the route names another computer. Nothing is migrated in
the permissions file, whose grants already name one computer each. The first
route change made for the workspace, for any service, rewrites the whole rules
file as routes.

Some addresses are used by several services. The Google Drive files API, for
example, is used by Google Drive, Google Docs and Google Sheets. The machine
routes a request by the service whose credentials latchkey used for it. So a
route set for Google Docs does not apply to a request latchkey made with the
Google Drive account's credentials. To send those requests the same way, set
the route for Google Drive as well.

Revoke all and Sign out do not change the route or remove these grants, and
neither does turning an account's permissions off. That is deliberate. The
machine's gateway runs the per-account permission check before it routes a
request, so a grant that is left behind allows nothing by itself.

### An agent asking for a proxy

An agent that finds a service refusing its machine's requests can ask, as part
of its permission request, for the service to be proxied through the user's
desktop: it sets the optional `proxy` field of a `predefined` or
`custom-service` payload to `true`.

```json
{
  "scope": "slack-api",
  "permissions": ["slack-read-all"],
  "proxy": true
}
```

On a `custom-service` request the ask is for the connection being created:

```json
{
  "domain": "api.example.com",
  "scheme": "https",
  "proxy": true
}
```

The field is a yes or no, and the gateway refuses anything but a boolean with
HTTP 400. It stores the ask and does nothing else with it: a proxy is not a
permission, so it never enters the request's `effect`, and the grant is the
same with or without it. A payload that leaves the field out, or sets it to
`false` or `null`, is stored as a request that asks for no proxy.

The approval dialog draws a **Proxy through my desktop** switch under the
permission list (under the summary, for a `custom-service` request), with a
line saying the agent asked for the service's requests to leave through this
computer. The switch starts on, because the agent asked,
and the line beside it spells out the route the service would then have: this
computer first, then the places its route names now. For a service at `[self]`
that is this computer and then the workspace's own machine, so the requests
still leave from the machine when this computer is not connected. The user can
turn the switch off, and the line then says the requests will keep leaving
from where they do now. The switch takes effect only with Approve: denying the
request, or closing the dialog, leaves the route as it is.

The route the dialog shows is worked out from the machine's snapshot.

The dialog draws no switch when there is nothing for the user to decide:

* The service's route already names this computer, wherever on it.
* The setting is not offered for the workspace: it has no machine of its own,
  or Imbue Studio does not know this computer's device id (the two conditions
  listed under [Proxy through my desktop](#proxy-through-my-desktop)).

With the switch left on, the approval of a request its machine does not keep
sends `policy.route` after `policy/grant`, with this computer first and the
places the route already named after it. A route that cannot be set stops the
approval there and leaves the request pending with the reason: the grant is in
force, the route is as it was, and approving again sends the route again. For
a request its machine keeps, this computer agrees to send the service's
requests out and the machine sets the route with the grant, in the one
`requests/resolve` that records the verdict (see
[End-to-end flow](#end-to-end-flow), step 6); an agreement that cannot be
written stops the approval before the machine is sent the verdict. With the
switch off, or with none drawn, the route is left alone.

The notice the agent receives says what became of its ask:

* This computer was put on the route: the notice ends with where the service's
  requests now leave from, naming each computer by the device id that
  `GET /devices` reports for it ("Requests to Slack now leave from the desktop
  host-3f9c, then your machine itself.").
* The user turned the switch off: "The proxy you asked for was not set up: the
  user turned it off."
* The setting is not offered for the workspace: "The proxy you asked for was
  not set up:" followed by the reason, such as the workspace not running on a
  machine of its own.
* The machine's route for the service already named this computer: the notice
  says where the service's requests already leave from, and that the proxy the
  agent asked for changed nothing.
* The dialog drew no switch although this computer is not on the route in this
  computer's copy: "The proxy you asked for was not set up: the approval
  dialog could not offer it. Ask again to set it up."

A request can only ask for the approving computer to be put first. To send a
service's requests through a different computer, or through several in a
particular order, the user opens the Adjust editor in the Permissions tab. An
agent cannot ask for that.

### Keeping a copy in the workspace

The routes behind this half live under
`/api/workspaces/<agent_id>/folder-syncs`: `toggle` turns syncing on or off,
`retry` brings a failed sync up again, `discard-copy` removes a copy the
machine set aside, and a `GET` on the collection itself answers how each
folder's sync stands. Every one of them answers the same rows. A sync is not a
permission and none of them touch the machine's policy: the sync is this
computer's own subprocess, so the page joins these rows with the shared paths
it reads from the machine's snapshot. A `shared_path` query parameter on the
read, given once for each shared path the page shows, adds a row for a path
that has never been synced, saying whether it could be
(`sync_unavailable_reason`).


Each shared path is one card, drawn as bands: the path, then one band per
setting, divided by rules that reach both edges of the card.

The **access** band is the WebDAV file server, reachable only while this
computer is awake and Imbue Studio is running. Its dropdown completes the sentence
"Agents in this workspace may": *Read only*, or *Read and write*. There is no
write-without-read, because `WRITE` is a strict superset of `READ` in the
gateway's own model. The card's remove button revokes this grant, and names
what else it will take -- *Revoke access*, or *Revoke access and remove copy*
when the machine is holding one.

The **sync** band is a checkbox, "Keep a synchronized copy in the workspace", and
an `mngr pair` sync behind it. The workspace gets its own copy, so agents can
still reach it while this computer is asleep or offline; changes only move
between the two while Imbue Studio is running, since the sync is a process it owns. A
checkbox rather than the other arm of a radio, because it is additive: ticking
it revokes nothing, and the on-demand grant above stays exactly where it was.

Everything the checkbox has to say hangs off a short rule under it, so there is
one left edge rather than an indent to keep in step with the checkbox's width.

Only folders can be synced. unison, which `mngr pair` drives, has no native
single-file sync; a shared file says so in place of the option.

**Which way changes travel is not a question.** It is the access, said again:
read-only access means this computer to the workspace, read and write means both
ways. The band states which, in the same words the dropdown above uses --
"Since agents in this workspace may both **read and write** the folder, Imbue Studio
synchronizes changes between your computer and this workspace in both
directions." Changing the access moves a running sync onto it.

The one question a sync does raise is **which side wins when both changed the
same thing**, and only a two-way sync can face it -- so the clash dropdown
appears exactly when the access above makes it real. Changing it restarts the
running sync onto the new setting.

**Where it lands.** `~/synced_folders/<device id>/<whole local path>` on the
machine, so `/Users/me/notes` synced from device `host-abc` becomes
`~/synced_folders/host-abc/Users/me/notes`. Each part earns its place. Under the
*home* directory rather than the working directory, because the latter is a git
checkout and files synced in from a desktop have no business turning up as
untracked changes in it. Under the device id, because one workspace can be
synced with from more than one computer, and the same absolute path on two of
them names different directories. And the whole local path rather than the
folder's name, so two same-named folders cannot collide. The device id is this
install's own, from `<data_dir>/device_id` -- the same identity that stamps
workspace records.

**Status.** A sync spends nearly all its life up but idle, so "running" and
"moving bytes right now" are shown as different things: turning arrows and
*Syncing* while `mngr pair` reports a transfer in flight, a check and *Synced*
once it settles. Both come from `mngr pair`'s `pair_transferring` event, which
tracks unison's own narration of what it is doing.

Turning sync on returns immediately, with the row in *Starting*. Bringing one
up means an `mngr exec` round trip to the machine and then waiting on `mngr
pair` -- seconds, which is long enough that doing it on the request would
freeze the pane on the click that asked for it. Anything that goes wrong lands
on the row as *Failed* with the reason. The pane re-reads once a second while
any sync is alive, which is how every later transition shows up too; with
nothing live on screen it does not poll at all. Once a second because that is
how often `mngr pair` reports a transfer's progress, and the endpoint it polls
(`folder-syncs`) answers from the desktop process alone -- the read of the
machine's snapshot, which crosses to the machine over SSH, is not on that path.

**Add file** / **Add folder**, at the foot of the list, open the native picker
and share what it returns, read-only to begin with -- the row's dropdown widens
it, and starting narrow is the safer default for a path the user has just
pointed at. Outside the desktop app there is no picker, so the buttons are
replaced by the line that names the other route.

Adding a path, and changing one's access, both go through the gateway rather
than being computed here: Imbue Studio files a file-sharing permission request and
approves it in the same breath. The gateway owns how a path becomes a
permission -- the URL pattern over a percent-encoded WebDAV path, the verb set,
the traversal and mount-root checks -- and a second copy of that in Python
would be a security decision free to drift.

Doing so needs the request to name its **target**: the gateway otherwise writes
an approved effect into whichever permissions file the *caller's* extension
context names, which for Imbue Studio is its own admin file. A file-sharing grant
landing there wedges the gateway, because that file declares no
`latchkey-self` scope schema and every later request against it then fails the
permission check. `POST /permission-requests` therefore accepts an optional
absolute `target`, honoured only when the caller's own context is the desktop
client's admin file -- an agent's context names its workspace's file and never
matches, which is what stops one workspace granting itself access through
another's.

Four more constraints are worth knowing:

* Starting a sync checks only what the next step needs: an absolute path that
  is a directory and exists. It is deliberately **not** the check a share path
  goes through. Running that here read as a boundary and was not one -- the
  caller with the strongest claim to be policed is the restore at launch,
  reading `<data_dir>/folder_syncs/*.json`, which sits beside this app's own
  signing key and latchkey credentials. Anything able to edit that file can
  read those and reach the workspace directly, so checking the path on the way
  out defends against an attacker who has already won.
* Two workspaces may each keep their own copy of one folder: the copies land
  under different machines' home directories and unison keys each pairing's
  archive by both roots, so the two cannot see each other. What is refused is
  two *overlapping* folders in the **same** workspace, where the copies nest.
* A sync runs only while Imbue Studio does, but the choice to keep a folder synced is
  remembered in `<data_dir>/folder_syncs/<agent_id>.json` and started again at
  launch. Restoring never starts a stopped workspace: a sync whose workspace is off
  lands on its row saying so.
* Every change of destination is asynchronous, in both directions. A click
  records where the user wants the folder (`activity`: ACTIVE / INACTIVE /
  DISCARDED) and returns; the row then reports how far the app has got
  (`state`: *Starting*, *Restarting*, *Stopping*, *Removing*, ...) until it
  settles. So the checkbox always shows what was asked for and the status
  beside it shows what is true. A sync that fails on its own keeps its
  checkbox ticked -- the user still wants it -- with the reason beside it. A
  settled STOPPED sync shows no status at all: the unticked checkbox already
  says it is off.
* *Starting* and *Restarting* are the same work told apart. A restart is what a
  changed setting needs, and the files are already on the machine, so the user
  is waiting on a handshake rather than on a folder being copied across.
* Turning sync off does not throw the machine's copy away. It is renamed from
  `~/synced_folders/<device id>/...` to `~/inactive_synced_folders/<device id>/...`
  -- a rename, so it costs no copying however large the folder is -- and the
  record is kept, saying so. Turning sync on again moves it back, which is what
  makes resuming pick up the files that were already there instead of
  re-fetching them. So a remembered sync is in one of three states: **ACTIVE**
  (running), **INACTIVE** (not running, copy set aside), **DISCARDED** (not
  running, copy deleted on request). Only ACTIVE ones restart at launch.
* Removing the set-aside copy is its own action (`folder-syncs/discard-copy`), offered
  on the row once syncing is off. Turning syncing off never folds it in: the
  point of setting a copy aside is that turning syncing back on resumes from
  it.
* Anything already sitting where a copy is being set aside is deleted first.
  Nothing but Imbue Studio writes under `~/inactive_synced_folders`, so something
  there is a mistake rather than a file to preserve, and refusing instead would
  strand the copy being set aside. The agent-facing `file-sharing` skill says
  so, in default-workspace-template.
* The last two states are what Imbue Studio last did, not what is certainly on the
  machine: an agent owns its own filesystem and may have deleted the copy
  itself. Every path that acts on one tolerates finding the opposite -- turning
  sync on with the copy gone just creates an empty directory and re-fetches,
  and deleting a copy that is already gone is not an error.
* Unsharing a path stops its sync, deletes the machine's copy, and forgets the
  record. The copy goes because nothing would be left to offer it from: the
  pane draws its rows from the shared paths, so a copy whose path is gone has
  no row, no button, and nothing that would ever mention it again -- it would
  simply sit on the machine's disk. This is a destination like any other, so
  the same converger walks to it, stopping a running sync on the way; a copy
  that only a store record knows about (a sync turned off before Imbue Studio last
  quit) is reached from that record.
* Pairing always runs with `--no-require-git`, so syncing never checks out a
  branch, fetches, or stashes on either side.
* When you turn on **Keep a synchronized copy**, Studio counts the folder
  and asks you to confirm, saying how many files it holds and how deletions
  travel for the access you granted. The same reminder stays under the
  switch while sync is on.
* A two-way sync offers **Never delete files on this computer**, off by
  default. With it on, nothing the workspace does deletes a file in the
  folder here: a deletion there is skipped on every pass, so the file stays
  on this computer, and a file moved there leaves its old copy here too.
  Deletions made on this computer still reach the workspace.
* A gain of 10,000 files or 5 GiB appears in the notification feed, already
  read, and on the folder's row. Studio compares complete counts of the same
  directory, and a missing, unreadable or replaced directory starts a new
  baseline. Disk-space warnings follow the resource settings for the computer
  or workspace.

The sync half touches no latchkey state, so it works and its status shows even
when the gateway is unreachable. A build with no root concurrency group offers
no sync option at all rather than one that cannot work.

### An agent asking for a synchronized copy

An agent can ask for the copy as part of its file-sharing request: the
payload's optional `sync` object (`{"sync": {"conflict": "NEWER"}}`, with
`conflict` one of `NEWER`, `THIS_COMPUTER` or `WORKSPACE` and defaulting to
`NEWER`) says the agent would like the folder kept synced as well as shared.
The gateway validates and stores it and does nothing else with it: a sync is
not a permission, so it never enters the request's `effect`, and the grant the
gateway writes is the same with or without it.

The approval dialog draws the same sync band the Local files card does -- the
same switch, explanation, direction sentence and clash dropdown, from one
shared component, so the two cannot drift -- under the path input. The switch
starts on when the agent asked and the path can be synced, and off otherwise; a
line under it says the agent asked, so the user knows whose idea it was. The
clash dropdown starts on the rule the agent named. A path that cannot be
synced (a file, a folder inside one this workspace already syncs) greys the
switch out with the reason, exactly as the card would, and the switch starts
off however the agent asked. The user can flip it either way: a sync the agent
did not ask for can be turned on, and one it did ask for turned off.

Approve carries the choice (`sync`, `sync_conflict`) with the path. A sync
that cannot be started is refused **before** anything is granted -- the
request stays pending with the reason, so the user can turn the switch off or
pick another folder and approve again; refusing afterwards would leave a grant
the dialog never reported. Otherwise the grant is made as usual and the sync
is started on it, travelling the way the granted access dictates (read-only
means this computer to the workspace, read and write means both ways), by the
same code the card's switch runs. The sync is keyed by the workspace's
primary agent, as the card keys its own, and not by the chat that filed the
request: the workspace is the one on the host the request was filed from,
whatever agent the request names. The notice the agent receives says where the
copy lands (`~/synced_folders/<device id>/<path>`), since that is the path it
will read; when the agent asked for a sync and the user turned it off, the
notice says the copy was not enabled, so the agent does not go looking for it.
Starting is asynchronous, so the notice reports what was set in motion; the
Local files card is where its progress shows.

## Agent-side responsibilities

Agents are expected to:

* Detect the three blocked outcomes from the gateway response.
* POST a permission request to the gateway's `permission-requests`
  extension (`POST /permission-requests` with `scope`, `permissions`,
  and `rationale`) -- or, for a domain the catalog has no service for, a
  `custom-service` request naming the domain (see [Creating a connection an
  agent asks for](#creating-a-connection-an-agent-asks-for)), or, for a path
  on the user's computer, a `file-sharing` request naming the path and access
  and, if it wants a copy it can reach while the user's computer is offline,
  a `sync` (see [An agent asking for a synchronized
  copy](#an-agent-asking-for-a-synchronized-copy)).
  A `predefined` or `custom-service` request may also carry `"proxy": true`,
  when the service refuses requests from the workspace's machine (see [An agent
  asking for a proxy](#an-agent-asking-for-a-proxy)).
* Stop the turn and wait. The agent will receive a message from the
  desktop (through the workspace's chat app) with the decision and can
  decide whether to retry.

The detection-and-wait logic for Claude Code lives in the
`default-workspace-template` repository's `connect-external-service` skill
(its `references/latchkey.md`), not in this monorepo.
