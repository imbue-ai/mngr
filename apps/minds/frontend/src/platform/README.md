# The platform layer

`src/platform` is the only part of the front end that reaches a server.
Every other module calls a client, and the platform adapter decides how that client's requests travel.
The design is `specs/web-desktop-consolidation/phase_3_front_end_seam.md`; this file is how to work in the directory.

## What is here

| Path | What it holds |
|---|---|
| `adapter.ts` | `PlatformAdapter`: the clients, the state feed and the capabilities of the platform the app runs on |
| `current.ts` | `getPlatform()`: the adapter of the running app. The web build resolves it to `current.web.ts` (see "The web adapter") |
| `notices.ts` | What a platform itself has to tell whoever is at the page, which the shell draws where it draws the app's own conditions |
| `result.ts` | `ClientResult`, the one shape every client method answers, and its readers |
| `answers.ts` | Readers for the few call sites that quote what a response, or the lack of one, said |
| `deviceAccount.ts` | The id of the device's own account, which has no session with the connector |
| `capabilities.ts` | What a platform can do, as named booleans |
| `connector/`, `workspace/`, `machine/`, `lifecycle/`, `account/`, `computer/` | One directory for each client: its interface, and the methods both platforms share |
| `feed/` | The frames a state feed delivers to the stores, whichever platform produced them |
| `desktop/` | The desktop adapter: its transport, its feed (the socket to the local backend), and every method that is written against the local backend |
| `web/adapter.ts` | The web adapter: every client assembled for a page the connector serves |
| `web/account/` | The web's account client, and what it holds of an account in the tab: its data key, encryption, a workspace's SSH key, and reading and writing workspace records at the connector |
| `web/feed/` | The web's state feed: the producers of the frames the desktop's socket delivers |
| `web/machine/` | The web's machine client: the signed path to a workspace's machine, the keys it is travelled with, and the requests group of a platform with no backend |
| `web/signin/` | A browser sign-in from a tab: the sandbox the connector lends, the client of its service, the flow that carries an account from it to a workspace's machine, and the callback address of a sign-in whose login page opens in the owner's own browser |
| `machine/signInSession.ts` | What the shell draws of a sign-in the page itself has to show: a browser in a frame, or the login page it opens in a tab of the person's own browser |
| `machine/operations.ts`, `machine/shapes.ts` | The owner's operations as the front end sends and reads them, and the check that an answer has the shape it is read in |
| `machine/choosing.ts` | Which of two senders an operation goes through, by the machine's status, and the status kept for the life of the window |
| `web/transport.ts`, `web/deploy.ts`, `web/channel.ts` | How the web reaches the connector that served the page, the check that a tab is not behind that connector, and the browser's release channel |
| `web/workspace/` | How the web reaches a workspace at its share address, and a workspace's addresses there |
| `web/lifecycle/` | The web's lifecycle client: operations the tab itself carries out, through the connector alone |
| `web/signing/` | What travels on the signed path: the signature profile, the client that signs a request and verifies its answer, the encrypted envelope, and the contract the doorway holds too |
| `errorReports/` | How the page reports a failure its own code did not handle, on every platform (see "Error reports") |
| `web/errorReports/`, `desktop/errorReports.ts` | What each platform answers about a report: whose choice governs it, and where it goes |
| `bugReports/` | `PlatformBugReports`, the adapter's `bugReports` member: what a bug report a person files by hand is filed with (see "Bug reports") |
| `web/bugReports/`, `desktop/bugReports.ts` | How each platform files one: the page itself, straight to Sentry, and the local backend |

## Which client a call goes on

A call goes on the client of whatever owns the state it reads or changes.

| Owner | Client |
|---|---|
| The connector: accounts, shares, leases, backup repositories | `connector(accountId)` |
| A workspace's container: sharing grants and materials, update state, backup state, suggestion switches, whether its agents load their AI accounts' connectors, visiting agents, a message for one of its chats, and what its pages in Settings show | `workspace` |
| A machine: its stored accounts, its registered services, its policy, its routes, its pending permission requests, and the status of its doorway | `machine` |
| Creating a workspace and running its lifecycle | `lifecycle` |
| Signing in and out, an account's keys, workspace records | `account` |
| This installation's own state, anything that needs this computer, and what a workspace may use of this computer | `computer` |

A handler that changes state of two owners is one method, on the client the spec's section 4.6 gives it.

The lifecycle client holds only what every platform can carry out.
What the desktop alone keeps about a create or a destroy is on the computer client: a create attempt's record, its retry and the discard of what an interrupted one left, or of the workspace one made before it failed (`computer.createAttempts`), the home page's extras, a failed destroy's dismissal, the kernel fix, the backup operation and its log, and linking a workspace to an account.

## A client is assembled from groups

A client's interface is a set of named groups, and each group is a file.
`workspace/client.ts` lists the groups of the workspace client, and `workspace/sharing.ts` is one of them.
The desktop's implementation of a group of desktop methods is the file of the same name under `desktop/`, and `desktop/workspace/client.ts` assembles them.
Adding such a group is one interface file, one desktop file, and one line in each of the two `client.ts` files.
A group of shared methods (`workspace/suggestionSettings.ts`, `machine/doorway.ts`, and each group `connector/shared.ts` assembles) has no desktop file: its own file builds it over a fetcher or over the workspace's routes, which the desktop's `client.ts` supplies.
A shared group that needs something only one platform has takes it as an option, and that platform's file hands it in: `connector/sharedWithMe.ts` and `connector/shares.ts` are built by each adapter, and `desktop/connector/` holds what the local backend does for them (see "What is shared with an account, and the shares it holds").
The machine client's shared groups are built over a sender, which the desktop chooses for each call (see "The machine client").
A shared group may also take what another client answers.
`workspace/heldSettings.ts` writes into a workspace what its owning account's settings say it should hold, through the workspace's routes, and takes that source from the account client (`account/heldSettings.ts`), which each platform reads its own way.
`account/plan.ts` builds an account's plan section from two reads of the connector client's `plan` group, and takes from its platform what the platform alone knows of the section (see "An account's plan").

## Two kinds of method

- A **shared method** is written against the owner's own route and takes a fetcher from the adapter.
  It lives in the client's directory and is the same code on every platform.
- A **desktop method** is written against a handler of the local backend and lives under `desktop/`.
  It sends the request the front end sent before the clients existed: the same method, path, query, body and init.
  Its name and arguments are those of the handler it calls, one method to one handler.
  It answers the handler's body untyped, and the code that read that body before still reads it.

The lifecycle client is the exception to "one method to one handler".
Its methods are named for what a page needs, and each platform carries one out with as many requests as it takes (see "The lifecycle client" below).

A desktop method uses one of the transport's two requesters, and which one is part of the request it sends: the model that reads its result relies on it.

| The method calls | What is sent | A request that got no response answers |
|---|---|---|
| `transport.request(path, init)` | The init exactly as given | No body |
| `transport.json(path, init)` | The init with the window's session named beneath it | A sentence under `error` |

A method that opens a stream calls `transport.openEventSource(path)`.
A method that hands back a response that is not read as JSON calls `transport.raw(path, init)`.
An address for an `<img>` or an `<iframe>` is a method that answers a string.

## The machine client

`machine/client.ts` is eight groups, and its methods are the owner's operations (`specs/web-desktop-consolidation/phase_8_owner_operations.md`, and `phase_10_machine_update.md` for the update of a machine's own software).
Every method but `requests.list`, `requests.grant`, `requests.deny` and `credentials.signInSession` takes the workspace it is about, and every method but `credentials.prepareSignIn` and `credentials.signInSession` answers a `ClientResult`.

| Group | Methods | Implementation |
|---|---|---|
| `doorway` | `status` | Shared on the desktop; read through the signed path on the web |
| `doorway` | `keptStatus` | Shared (`machine/choosing.ts`) |
| `state` | `snapshot`, `catalog` | Shared, and a desktop one |
| `credentials` | `add`, `clear`, `check` | Shared, and a desktop one |
| `credentials` | `signIn`, `cancelSignIn`, `prepareSignIn`, `signInSession` | One for each platform |
| `browserState` | `export`, `import` | Shared; nothing on the desktop calls it |
| `services` | `register`, `remove` | Shared, and a desktop one |
| `policy` | `grant`, `toggle`, `revoke`, `route` | Shared, and a desktop one |
| `requests` | `listKept`, `resolveKept` | Shared |
| `requests` | `list`, `hasReadPending`, `get`, `resolutions` | One for each platform |
| `requests` | `resolve`, and `grant`, `deny` for the kinds that concern a computer | Desktop only |
| `update` | `read` | Shared |

**A sender.**
A shared group (`machine/state.ts`, `credentials.ts`, `browserState.ts`, `services.ts`, `policy.ts`, `update.ts`, and the two kept methods of `requests.ts`) is written once over an `OperationSender` (`machine/sender.ts`): a read is the operation's name, and anything else its name and one JSON object.
`createDoorwaySender` sends an operation to the doorway's own route, `/doorway/v1/<operation path>`, with the machine's doorway fetcher.
The desktop twin, `desktop/machine/backendSender.ts`, sends the same body to the backend's route of the same path, `/ui/api/workspaces/<workspace id>/machine/<operation path>`, which answers the same shape for a machine that runs no doorway.
An operation's name is its path with `/` written as `.`, which is how a doorway's status lists it (`OPERATION_NAMES` in `machine/operations.ts`).
A send that has to outlive the page that made it (a denial) says so in its options.

**Choosing.**
`machine/choosing.ts` is the sender each platform's groups are built over, and it decides for each call between the machine's doorway and the platform's other path.
The desktop's other path is its backend.

| The machine | The desktop |
|---|---|
| Names the operation in its status | Sends it to the doorway |
| Does not name it, or runs no doorway (the status answers `NO_DOORWAY`) | Sends it to the backend |
| Could not be asked for its status | Answers that failure, sends nothing, and asks for the status again with the next operation |
| Answers `NO_DOORWAY`, or `NOT_FOUND`, to an operation its status named | Reads the status again and sends the operation once more by what it then says |
| Has come to name an operation its status did not, so the backend refuses to make the change beside the doorway (`OPERATION_OWNED_BY_MACHINE`) | Reads the status again and sends the operation to the doorway once the status names it; answers the refusal when it still does not |

A machine's status is read the first time a page, or the read of its workspace's update row, needs the machine, and kept for as long as the window lives, and so is the answer of a machine that runs no doorway.
`doorway.keptStatus` answers that kept status, reading it only when none is held, so a page that reads something else of it sends no request of its own.
The one thing it reads again is a kept status that says the agent listener is not serving: a doorway keeps trying to bring its listener up, so each ask of such a status reads it anew, and the notice a page draws from it does not outlive what it reports.
A workspace's update can replace the doorway under it, which may then name operations the one before did not.
So a read of the machine's update (`update.read`) that names another `installed_version` than the kept status's `package_version` drops that status, and the next ask reads it again.
Both files carry a `CLEANUP:` comment for phase 14, which deletes the backend's routes and the choice with them.
The web has no backend, so its other path refuses (`OPERATION_NOT_SERVED`), and an operation a machine does not name is one the web cannot carry out (see "The web's machine client").

**A machine that keeps its own requests and routes.**
A doorway that names `policy.route`, `requests` and `requests.resolve` is one whose machine sets its own routes, keeps every pending request and its verdict, and leaves the grants for a computer's own features to each computer.

| What a page does | That machine | Any other machine |
|---|---|---|
| Sets a service's route | `policy.route` reaches the doorway, which writes the route alone | `policy.route` reaches the backend, which writes the route with the grants its computers need |
| Puts this computer on a route | `computer.deviceGrants.setRouteAgreement`, then `policy.route` | `policy.route` |
| Records a verdict | `requests.resolveKept`, with the grant an approval of a third-party request writes, and then tells the agent itself (`workspace.chatMessages`) | `policy.grant`, then `requests.resolve`, whose backend sends the agent the notice it is handed |
| Approves a request for a computer's own feature | `requests.grant`, which does the computer's part and answers the notice, then `requests.resolveKept` | `requests.grant` |
| Denies any request | `requests.resolveKept` | `requests.resolve` for a third-party kind, `requests.deny` for the others |
| Allows a request for a predefined service once | `requests.grantKeptLimited`, where the doorway also names `requests.grant-limited`, and then tells the agent itself | Not offered |

`policy.route` is chosen like every shared method, since the backend answers a route of the same path.
`listKept` and `resolveKept` have no route in the backend, so they are built over the doorway's sender alone: a caller sends them for a request the backend says its machine keeps (`is_kept_on_machine`, which the backend knows from what the machine last listed, so a machine that cannot be reached just now is not asked).
`resolveKept` refuses a request another client gave the other verdict with `REQUEST_RESOLVED`, which carries the verdict the request has.
`grantKeptLimited` is built the same way, and is refused the same way: it gives a request the verdict `GRANTED` with a grant that holds for a number of requests, which the machine keeps beside its policy.
A request's dialog offers it only where the machine's status names `requests.grant-limited` (`isLimitedGrantServed` in `models/requestMaterial.ts`).
A page whose `resolveKept` got no answer that says what became of the request reads `listKept` for the verdict the machine holds: the one it sent stands, and it then tells the agent as it would have.
`requests.list` and `requests.get` answer the requests of both kinds of machine, which the backend reads from each.

**A browser sign-in.**
`credentials.signIn` answers once a sign-in has ended, with the machine as it then stands and the account it stored, and `cancelSignIn` ends one.
The desktop's opens a browser on the user's computer (below).
The web's runs in a browser the page itself has to show, so two more methods say what the shell needs of it (see "A browser sign-in from a tab"):

| Method | Web | Desktop |
|---|---|---|
| `prepareSignIn(workspaceId)` | Starts on a sandbox for a sign-in that is likely to follow | Does nothing |
| `signInSession()` | What the shell's layer draws (`machine/signInSession.ts`), or null | Always null |

A session's `ownBrowser` is null for a sign-in in a browser the page shows in a frame.
For one whose login page the person opens in a tab of their own browser it holds that page's address once there is one, and whether they have opened it, and the session then has no frame, no tab of a frame's and nothing to remember.

The shared code calls `prepareSignIn` when a request's dialog opens on a service that signs in through a browser and whose selected account has no credential that works (`InboxModel`), and gives a browser nobody asked a sign-in of up when the dialog closes or moves on to a request that runs no browser sign-in.
The Permissions tab's Add connection prepares nothing ahead.

**The browser a machine keeps.**
`browserState.export` and `browserState.import` hand out and take back the browser a machine keeps between sign-ins, where its owner chose that it keeps one.
Only a machine's own doorway names them: the browser of the user's own computer is never handed out.

**A machine that updates its own software.**
A doorway that names `update` is one whose machine installs a newer release of its own software when its workspace's update asks it to, from inside the workspace.
No client starts that update or follows one: an owner starts the workspace's update, as for a machine that does not update itself.
The group's one method, `read`, answers what the machine holds: the version of its software, and how its last update went, with the end of what it printed.
Only a machine's doorway serves it: the doorway of the user's own computer does not name it, and no backend answers it, so on the desktop the group is built over the doorway's sender alone, as the two kept methods of `requests` are.
No page calls the group: the workspace client's update tracker reads it with a workspace's update row (see "Update rows").

**The routes only the desktop has.**
A browser sign-in and its cancel, and the requests the user's computer keeps, have no route in a doorway, and are methods written against the backend alone (`desktop/machine/credentials.ts`, `requests.ts`).
The sign-in, its cancel, `requests.get` and `requests.resolve` are under the same prefix as the backend's operations; `requests.list` is `GET /ui/api/requests`, `requests.resolutions` is `GET /ui/api/inbox/resolutions`, and `requests.grant` and `requests.deny` are `POST /requests/<request id>/grant` and `/deny`.

**Types and shapes.**
`machine/operations.ts` holds the snapshot, the catalog, each body and each answer, written by hand; the doorway's own are `libs/doorway/src/operations/types.ts`.
Every answer is checked where it comes in (`readAnswer` with a shape of `machine/shapes.ts`), and one that is not of its shape is a failure, so nothing behind the client reads an answer it cannot read.
A shape names what the front end reads and lets an answer hold more.
`machine/shapes.test.ts` reads every answer of the cases under `libs/doorway/tests/vectors/operations` with these shapes, which is what holds the three implementations to one contract.

**Failures.**
An operation's refusal is `{code, error, detail}`, and a machine the backend could not reach is answered as the machine pass-through answers it (`UPSTREAM_UNREACHABLE`, `UPSTREAM_TIMEOUT`, or the backend's own sentence with a remedy).
The web's sender refuses with codes of its own for a failure of its path (below).
No method words a failure: `src/machine/wording.ts` words every sentence a user sees from the `code`, and a code this build does not know reads as the general sentence of the action that failed.
`machineFailure` takes how the client gets current (`routes.gettingCurrent`), so that a sentence which tells an installed app to update tells a page to reload.
A caller that acts on a code reads it with `refusalCodeOf` (`machine/sender.ts`).

**What a client cannot do.**
The models and the views are the same on every platform, and ask a capability for what a platform may lack.

| The client has no | What the shared code does |
|---|---|
| Browser to sign in with (`hasServiceSignIn`) | A dialog and Add connection offer the form for typing a service's credentials in, where the catalog names any. For a service it names none for, they say it cannot be set up from there, and a request for it can be denied and not approved, unless the machine already holds a working account for it, which nothing has to be signed in to. Both platforms have one: the desktop on the user's computer, the web in a sandbox |
| Computer (`hasComputer`) | A request for a computer's own feature is drawn with the denial alone, whichever computers it was addressed to. The sections of the Permissions tab that concern a computer are not drawn |

A denial of either kind is recorded on the machine (`requests.resolveKept`), and the agent is then told from the page.

**What a page draws.**
The backend holds no logic about what a page shows.
`src/machine/` computes the Permissions tab, the two third-party request dialogs and the credentials form from the snapshot and the catalog, joined with what the computer client knows, and `models/machineState.ts` is where a model reads them: the catalog is asked for only when none of the snapshot's `catalog_version` is held, and two pages that open on one machine at the same moment share one read of its snapshot.
What only the user's computer knows comes from three groups of the computer client: `computer.thisComputer` (its device id and hostname, the home directory, whether agents may run commands on it, whether it can keep a folder in sync), `computer.folderSyncs` (how the sync of each shared folder stands, asked for the paths that are shared) and `computer.deviceGrants`.

## The web's machine client

A page the connector serves reaches a workspace's machine through the workspace's own container, which an agent controls.
So every operation is signed by the owner and encrypted to the machine, and its answer is signed by the machine and encrypted to the request (`specs/web-desktop-consolidation/phase_9_signed_path.md`).

| File | What it holds |
|---|---|
| `web/signing/contract.ts` | The paths, the content types, the key answer, the envelopes, the padding, the labels and the refusals, written by hand. The doorway's own are `libs/doorway/src/signed/types.ts`, and `contract.test.ts` holds the two together |
| `web/signing/profile.ts`, `client.ts` | The signature profile (`libs/doorway/docs/signature_profile.md`), and the client that signs a request and answers how the exchange ended: a verified answer, an answer with no signature, one whose signature does not hold, or none |
| `web/signing/envelope.ts` | The padding, sealing an inner request to the machine's key with HPKE, and opening the one answer to it |
| `web/workspace/reach.ts` | `machineFetcher`: the machine origin of the share gateway, which `/_health` names its owner under `services.machine` |
| `web/machine/keys.ts` | The keys of a workspace, from its record: the signing key by the layout of its host access, the answer key (`doorway_answer_key`), and the audience `vm:<host id>` |
| `web/machine/sender.ts` | The sender: one operation as one signed and sealed exchange |
| `web/machine/requests.ts` | The requests group, and what the tab holds of every machine's pending requests |
| `web/machine/client.ts` | The client: the shared groups over that sender |

**One exchange.**
The sender finds the workspace's machine origin, reads the workspace's keys, reads the machine's encryption key when it holds none or holds one that another answer key than the record's signed for (`GET /doorway/v1/signed/key`, signed and not encrypted), seals `{method, path, body}` to it, signs the envelope, and sends it to `POST /doorway/v1/signed`.
It hands back the status and the body the envelope's answer holds, marked as a pass-through's answer is (`answeredBy: "upstream"`), so nothing behind it tells the two platforms apart.
An answer is held to the key the record names and to the request it answers, and not to the tab's clock.

| What comes back | What the sender does |
|---|---|
| `KEY_UNKNOWN`, signed | Keeps the key the refusal carries, and sends once more |
| `CLOCK_REFUSED`, signed | Keeps the difference between the machine's clock and the tab's, and sends once more with the machine's time. The key answer's `now` teaches it the same |
| Any other signed refusal | Fails the call with the refusal as the machine gave it |
| An answer whose signature does not hold | Reads the record again, once, and tries once more when the answer key there is another. Otherwise `MACHINE_ANSWER_UNVERIFIED` |
| An answer with no signature, or none | `MACHINE_NOT_REACHED`: nothing unsigned is acted on |

Its own refusals have codes, which `src/machine/wording.ts` words: `NO_MACHINE_ORIGIN`, `NO_SIGNING_KEY`, `NO_ANSWER_KEY`, `MACHINE_NOT_REACHED`, `MACHINE_ANSWER_UNVERIFIED` and `OPERATION_NOT_SERVED`.
The path carries the status, every operation `OPERATION_NAMES` lists, and nothing else (`SIGNED_OPERATION_PATHS`).
An operation a machine's status does not name is refused with `OPERATION_NOT_SERVED` and never sent.
Its sentence says that the workspace has to be updated first, which updates its machine's software.
A send does not outlive its page: a request is sealed and signed before it leaves, which a closing page may not finish.
The client keeps the catalog each machine last answered, which a sign-in takes a service's registration from.

**The status** is read through the same envelope and kept as the desktop keeps it (`machine/choosing.ts`), and dropped as the desktop drops it, when a read of the machine's update names another version.
An update of the machine's software gives its doorway a new encryption key, which the sender learns from the refusal that carries it (`KEY_UNKNOWN`, above).

**A browser sign-in from a tab.**
A tab has no browser latchkey could drive, so the connector lends a sandbox that runs one, the shell shows its streamed browser in a frame, and the tab carries the account from the sandbox to the machine (`specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md`).
A sign-in that is a plain OAuth redirect shows no browser of the sandbox's: its login page opens in a new tab of the browser the owner runs the page in, and the sandbox only builds that page's address and exchanges the code the login ends with (`specs/web-own-browser-sign-in/spec.md`).

| File | What it holds |
|---|---|
| `connector/authSandboxes.ts` | The connector's four operations on a sandbox: claim one, start its session's clock, read how it stands, destroy it |
| `src/machine/signInBrowser.ts` | Which of the two browsers a sign-in runs in (`signInBrowserFor`), and the services whose sign-in is known not to work in the owner's own |
| `web/signin/secrets.ts` | The three secrets of one sign-in: the key the account travels under, and a token each for the sandbox's service and its Screen. The connector is given the digests of the two tokens and nothing else |
| `web/signin/sandbox.ts` | The client of a sandbox's own service, at an address of its own: each call but the one for its health carries the control token, none carries a cookie, and each is given up after a time of its own |
| `web/signin/flow.ts` | The sign-in: `signIn`, `cancelSignIn`, `prepareSignIn` and `signInSession` |
| `web/signin/callbackEntries.ts` | The entries of the origin's `localStorage` that carry the callback of a sign-in in the owner's own browser from the tab the provider redirected to the tab that waits for it, each under a key that holds the sign-in's `state` |
| `web/signin/callbackPage.ts` | The callback address, `<routePrefix>/sign-in-callback`: what a visit of it leaves for the waiting tab, and the sentence it shows (see "The web adapter") |
| `web/signin/refusals.ts` | The codes the flow refuses with |

| Step | What the tab does |
|---|---|
| Prepare | Claims a sandbox and, side by side, asks the machine for its browser under the sign-in's key (`browserState.export`, where the doorway names it); sends a claim again a second later, up to ten times, while the connector refuses it because another of the account's is under way; waits for a sandbox that was made for this claim to come up, for at most 180 seconds; gives it the key and no browser state, and reads from its answer the browsers it runs a sign-in in (`sign_in_browsers`) |
| Start, when the sign-in is asked for | Decides the browser the sign-in runs in, starts the session's clock at the connector, gives the sandbox the browser the machine handed out (none for an account that is new, and no second session at all for a sign-in in the owner's own browser), and names the service and the browser, with the machine's registration of a service it registered itself |
| Follow | Asks the sandbox how the sign-in stands once a second while the tab is seen, and at once when it is seen again |
| Hand over, in the owner's own browser | Takes the address of the login page from the sandbox's answer, for the layer's button to open; finds the callback that page's redirect left under the sign-in's `state`, sends it to the sandbox, and from then on asks how the sign-in stands whether or not the tab is seen |
| Deliver | Reads the one account the sign-in stored and sends it to the machine as the `bundle` of `credentials.add`, whose answer is the snapshot `signIn` answers |
| Remember, in the sandbox's browser | Where the layer offers it: has the machine keep the sandbox's browser (`browserState.import`), or keep none. A browser larger than a machine takes back is not sent |
| End | Asks the connector to destroy the sandbox, without waiting |

A sign-in runs in the owner's own browser when the sandbox lists `OWN` among its browsers, the catalog says the service's sign-in runs in a system browser, the sign-in is not of another account of a service that has one and names no `method`, and the service is not on the exclusion list (`signInBrowserFor`).
A sandbox from before it listed its browsers, or one its tier gave no callback payload, runs every sign-in in its own.
Until the sandbox has answered, the layer is drawn for the browser the sign-in will run in if the sandbox offers it.
The address of a login page is taken only when it is an `https:` address that carries a `state`: for any other the login the sandbox waits on is ended, nothing is opened, and the sign-in fails with `SIGN_IN_FAILED`.
The tab looks for the callback when a `storage` event names its key, when the tab is seen again, and each time it asks the sandbox how the sign-in stands, and takes only the entry under the `state` of its own sign-in.
An entry is removed once the sandbox has answered for it, with 200 or with `CALLBACK_NOT_EXPECTED` (the sign-in has ended), and is left for the next look when no answer arrived; every entry older than twenty minutes is removed as the page loads.
Nothing of a browser is sent to the sandbox or taken back for such a sign-in, and what the machine keeps of its browser stays as it was.

Nothing of the owner's reaches a sandbox before the sign-in is asked for.
A step that failed stands in the session with `retry`: a login that failed is tried again in the same sandbox, and a delivery that did not reach the machine is sent again without a second login.
A failure of the remember step fails nothing, and the session stays to say that the browser was not remembered.
A session whose time ran out starts over in another sandbox, and ending a sign-in ends the sandbox's browser and destroys the sandbox.
The flow's own refusals have codes too: `SANDBOX_UNAVAILABLE`, `SANDBOX_LIMIT`, `SANDBOX_NOT_REACHED` and `SANDBOX_EXPIRED`, and a login that failed or was ended is refused with the desktop's `SIGN_IN_FAILED` and `SIGN_IN_CANCELLED`.
A machine whose doorway does not name `credentials.add` is refused before a sandbox is claimed (`OPERATION_NOT_SERVED`).
A sign-in that names a `method` (GitHub's `APP`, `src/machine/githubApp.ts`) names it only to a sandbox whose health lists that method for the service (`sign_in_methods`): one from before methods ignores the field and would run the service's own sign-in in its place, so it is given up and the sign-in is refused with `SIGN_IN_FAILED`.
`web/signin/fakeSandbox.testing.ts` stands in for a sandbox, and `web/fakeConnector.testing.ts` for the connector that lends one.

**A change the machine did not confirm.**
The container carries each request, so it can drop one (`MACHINE_NOT_REACHED`), answer one itself (`MACHINE_ANSWER_UNVERIFIED`), or have the doorway refuse a copy of one: a refusal outside the envelope is signed for any request that carried a signature.
It also names the machine origin, in its share gateway's answer, so it can stop naming one (`NO_MACHINE_ORIGIN`).
One such refusal, for a path the listener does not serve, has the code an operation that is not served answers inside the envelope (`NOT_FOUND`), so the sender reads it as `MACHINE_NOT_REACHED`.
None of these says the machine carried the change out, and only this path gives them.
For a change that takes access away (a permission turned off, a revocation, an account signed out) that ends in any of them, the Permissions tab says the machine did not confirm it and offers to stop the workspace, which goes through the connector (`isChangeUnconfirmedCode` in `src/machine/wording.ts`).

**The requests group.**

| Method | On the web |
|---|---|
| `list` | What the tab holds of every machine, with each workspace's name and colour from its record, every entry `is_kept_on_machine`. It sends nothing |
| `hasReadPending` | Whether the feed's poll has read the machines, and named what it found, at least once. Until then `list` answers none because nothing has answered yet. The desktop's backend answers `list` itself, so there it is always so |
| `get` | The entry of the machine's `requests`, with no dialog content, or a refusal coded `UNKNOWN_REQUEST` |
| `listKept`, `resolveKept` | Shared, over the sender. What `listKept` answers is kept, and a request `resolveKept` gave a verdict leaves what is held at once |
| `resolutions` | The verdicts of the machine's `requests` |
| `resolve`, `grant`, `deny` | Not offered |

## What a workspace may use of this computer

`computer/deviceGrants.ts` is the grants for this computer's own features and for the Studio API: the paths it shares, the commands it runs, the verbs of the Studio API, and the services whose requests it agrees to send out.
Its methods are written against the backend (`desktop/computer/deviceGrants.ts`), under `/ui/api/workspaces/<workspace id>/machine/device-grants`.

| The workspace's machine | `get` answers | A write answers |
|---|---|---|
| Leaves each computer its own grants | This computer's list, in the shape of the snapshot's `own_permissions` | That list as the write left it, and no snapshot |
| Holds them in its own policy | No list | The machine's snapshot where the backend has it, and no list |

The Permissions tab draws Local files, Other workspaces and This computer from the list when there is one, and from the snapshot's `own_permissions` otherwise.
A write that answers neither a list nor a snapshot is followed by a read of both.
`setRouteAgreement` is for the first kind of machine alone: a route that names this computer lets a service's requests through only once this computer has agreed, so a page agrees before it sets such a route, and takes the agreement back after it sets one that no longer names this computer.
A platform with no computer has none of these, and its pages offer none of those sections.

## The lifecycle client

`lifecycle/client.ts` is three groups, the same on every platform.

| Group | Methods | What each answers |
|---|---|---|
| `creation` | `formOptions` | A result |
| `creation` | `create` | An operation, or the refusal to begin one |
| `creation` | `resume` | The operation of a create that is under way, by its id |
| `creation` | `entryWhileCreating` | The address that opens the workspace a create is making while the create goes on, or null: on the desktop, always null |
| `workspaces` | `start`, `stop`, `restart`, `destroy` | An operation, or the refusal to begin one |
| `workspaces` | `destroyUnderWay` | The destroy already running on a workspace |
| `workspaces` | `resize`, `rename`, `recolour`, `machineSize` | A result |
| `recovery` | `state` | A result |
| `recovery` | `recover` | An operation, or the refusal to begin one |
| `recovery` | `recoveryUnderWay` | The recovery already running on a workspace |

The group has no list of creates that did not finish and no method that discards one: no platform needs either from it.

Whatever takes time is an `Operation` (`lifecycle/operation.ts`): an `id`, `subscribe`, and a `result`.

- `subscribe(listener)` calls the listener at once with the progress so far, and again each time it changes: the step under way, the steps before it, the log lines, and how far along the operation reads: measured where the platform measures it, and on the web estimated for a create from how long each of its steps usually takes (`web/lifecycle/stepEstimate.ts`), with a step that runs long still moving, ever more slowly.
- `result` settles when the operation ends and never rejects.
  A failure (`ok: false`) is a request the operation needed that was refused or went unanswered.
  An operation that ran and reports its own end answers that as its body (`outcome: "done"`, `"failed"`, `"declined"`).
- A method that starts an operation answers `StartedOperation`: the operation once the platform has it under way, or the refusal to begin.
- A platform need not keep track of an operation nobody is subscribed to.
  A caller therefore subscribes before it waits on `result`, and unsubscribes when its page is left; `operationEnd(operation)` does both for a caller that only wants the end.

The desktop's operations are under `desktop/lifecycle`: `createOperation.ts`, `destroyOperation.ts` and `restartOperation.ts` each watch what the backend runs, by polling its status and reading its log stream, over `watchedOperation.ts`.
They ask the backend nothing until something subscribes, and stop when the last subscriber leaves.
A start and a stop are over when the backend answers, so their operation has already ended when it is handed out.
The client is handed a function, which it calls for each workspace whose machine a start brought up or whose restart ended in anything but a decline; the adapter hands it one that reads the workspace again (see "How current a window's reading is").

A model consumes an operation and keeps what its page shows:

```ts
const started = await platform.lifecycle.workspaces.destroy(workspaceId, {
  schedule,
});
if (!started.ok) return showRefusal(started);
const unsubscribe = started.body.subscribe((progress) => {
  status = progress.step;
  logText = progress.logLines.join("\n");
  redraw();
});
```

A model must not learn which platform it is on: it reads steps, log lines and results, never a route or a status of the backend's.

**A machine's size.**
`workspaces.machineSize` answers what the settings page shows of a machine's size and, when asked, whether the account may change it and to what.
For a machine the connector holds (an Imbue Cloud one), that is the shared method `readMachineSize` (`lifecycle/machineSize.ts`), over the connector client's `machines` group: the size is read from the connector's list of the account's machines, and what the machine may be resized to from `GET /machines/{host_db_id}/size-options`.
The connector alone knows which sizes there are and how a plan's quotas are counted, so the front end holds neither: it draws the choices it is answered.
What it keeps is which plans see the size controls at all, and under which statuses a resize is held back.

| Platform | Where a machine's size is read |
|---|---|
| The web | The shared method, as the signed-in account |
| The desktop, a machine on this computer's own providers | The local backend, which answers what the provider recorded |
| The desktop, an Imbue Cloud machine | The local backend names the account the workspace is under and the machine's host id (`connector_machine`), and says whether the app is restarting the machine; the shared method then asks the connector as that account, through its pass-through |

A resize is sent to the connector's resize route on the web, and to the local backend on the desktop, which sends an Imbue Cloud machine's on to the connector.
Either way the connector's refusal is what the page is told.

## What a client asks of a workspace

What a client asks of a workspace is a shared method: written once against the connector and the workspace's own routes, and run on every platform.
Such a method reads or asks, and is never a sequence a client must remember to finish: the workspace does the work, and says how it stands.
A workspace's backups are one (see "A workspace's backups"), and its sharing is another (see "A workspace's sharing").

- Every request to a workspace route goes through `WorkspaceRoutes.call` (`workspace/routes.ts`).
- A method keeps nothing between its requests. What a window shows of a workspace is what it last read (see "How current a window's reading is").

The desktop still meets workspaces on a template from before the routes, and chooses for each operation with `routeOrOlderPath` (`desktop/workspace/routeOrOlderPath.ts`).

| The workspace | The desktop |
|---|---|
| Serves the operation | Runs the shared method |
| Is on a template from before the route | Calls the local backend's handler, which runs its older command |
| Has a compatibility number this build does not know | Refuses with `newerWorkspaceFailure` (`workspace/refusals.ts`), and takes no older path |
| Could not be asked | Answers what its page shows for a workspace that cannot be reached, and asks the backend nothing, except for the backup verification flag, which the backend keeps and writes once the workspace runs |
| Was not asked, because this window's login with the backend has lapsed | Answers that refusal as the backend makes it, a 401 with no code (`loginLapsedFailure` in `workspace/refusals.ts`), and sends nothing more: the backend would refuse the older path's handler too |

`desktop/workspace/backupService.ts` and `desktop/workspace/sharing.ts` are the pattern.
`routeOrOlderPath` answers the lapsed login itself, so a method names only the other four ways.
A shared method that meets the lapse later, on a call a kept status let it send, answers the same refusal (`WorkspaceRouteCall.isLoginLapsed`).
A handler of the backend that only an older template still needs carries a `CLEANUP:` comment saying when it goes.
A shared method that has an older path of its own takes it as an argument: `workspace/suggestionSettings.ts` reads and writes the two suggestion switches through the workspace's routes, and through the chat app's own routes for a workspace whose status names neither operation, on a platform that hands it a way to reach that app.

`workspace/chatMessages.ts` sends one message to one of a workspace's chats.
It is how the agent that filed a permission request is told the verdict, for a machine that records the verdict and tells no one (`models/requestNotice.ts`).
A message carries an id that names the send, and the chat app delivers one id once, so two clients that both recorded a verdict tell the agent once.
It is one request with no second try.

| Platform | The route |
|---|---|
| The desktop | The chat app's own send route, `POST /api/chats/<chat id>/message` on the workspace's `chat` service (`createChatMessages`) |
| The web | A route of the workspace's shell, `POST /api/workspace/chats/<chat id>/message`, which passes the message on: the chat app admits a request from no other site (`createRouteChatMessages`) |

The workspace's status names the shell's route as the operation `chats.message.send`, and the send goes through `routes.call` like every workspace route.
A workspace that does not name it is on a template from before the route: nothing is sent, and the page says the agent was not told.
A 200 and a 202 (a message held while the chat is between agents) both count as told.

A send that fails says why (`ChatMessageFailureKind`), and the page words its notice by it (`agentNotToldNotice`):

| Kind | What happened | What the page says |
|---|---|---|
| `CHAT_NOT_FOUND` | The chat app answered a 404: the workspace has no such chat | The answer was saved, and the chat that asked no longer exists |
| `NOT_REACHED` | Nothing answered, or whatever carried the request answered for itself with anything but its refusal of a lapsed login or of a workspace too new for this build | The answer was saved, the workspace was not reached, and the chat's card shows the answer once it is open |
| `NOT_TAKEN` | Anything else: the chat app refused the message, the workspace serves no route for it or is too new for this build, or this client's login has lapsed | The answer was saved and the agent could not be told |

The desktop reads a 404 as the chat app's own only when the answer is the workspace's (`desktopCarriersOwnAnswer`) and its body is JSON.
On the web the shell passes the chat app's 404 on, and `routes.call` answers it as a failure of a route the workspace still names.
A failed send is logged to the console with its kind, status and body, which a bug report's console log then holds.

`workspace/accountConnectors.ts` reads and changes whether a workspace's agents load the connectors of their own AI accounts (claude.ai connectors, ChatGPT apps), which the Cloud connectors section of a workspace's Permissions page draws as one switch.
The workspace calls the setting its cloud connections and serves it at `GET` and `PUT /api/workspace/cloud-connections`, the operations `cloud_connections.read` and `cloud_connections.write`: `is_enabled`.
It is a shared method on every platform, with no older path: a workspace whose status names neither operation, or whose route answers a 501, is one to update.
A write is sent only for a flip the user made, since turning the connectors off also ends the chat's own question about them.

## A workspace's backups

A workspace sets up its own backups: it makes the repository's password, initialises the repository, installs the credentials, and tries a failed setup again by itself.
A client names where the backups go and supplies the storage that destination needs, and nothing else.
`workspace/backups.ts` holds the shared methods.

| Method | What it does |
|---|---|
| `readBackupState` | Reads everything a client reads about a workspace's backups: the destination, how the setup stands, whether credentials are in place (`is_configured`), the verification flag, and who holds the backup lease |
| `writeBackupDestination` | Names the destination, with its storage where the client has some |
| `supplyBackupStorage` | Gets Imbue Cloud storage for a workspace that awaits it, and hands it over |
| `turnBackupsOn` | Reads the state, names Imbue Cloud with no storage, and supplies a workspace that then awaits it. A workspace under no account, which nobody can supply, is named the destination it had again |
| `turnBackupsOff`, `useOwnBackupStorage` | A write of the destination each, as a page asks for it |
| `changeBackupStorage` | Carries out what a storage form names, on every platform: `turnBackupsOn` for Imbue Cloud's storage, `useOwnBackupStorage` for storage of the user's own |
| `writeBackupVerification` | Turns the checking of the workspace's backups on or off |
| `backupCredentialsToMirror` | Says what brings a workspace's record up to date with the credentials the workspace uses |

A repository at the backup store has one token, and asking the connector for credentials again ends the one the workspace holds.
`supplyBackupStorage` therefore reads the workspace's state first and asks the connector only for a workspace whose destination is Imbue Cloud and whose setup reads `AWAITING_STORAGE`.
When the plan has no room it deletes the backup of the account's oldest destroyed workspace (`backupRepositories.freeRoom` on the connector client) and asks again.
That deletes the repository alone, of the destroyed workspace whose record names the earliest time of its destruction, among those whose backup the platform is not reading.
The supply asks its platform which backups are being read before each freeing (`backupsBeingRead` in `BackupStorageDeps`) and hands `freeRoom` their workspaces to pass over.
The desktop answers the workspaces whose backup the local backend is downloading (`GET /ui/api/backups/exports-in-flight`), and a platform that reads no backup gives no such read, so none is passed over.
When the desktop cannot learn which backups are being downloaded it frees no room, and the supply ends as a failed request.
One request deletes a bounded part of a repository, and the room is the plan's again only once all of it is gone, so `freeRoom` repeats the delete of that one repository until it is gone, and answers a failure when it still is not after `REPOSITORY_DELETE_MAX_CALLS` requests.
A refusal because the backup lease is held is waited out, and the same credentials are sent once more.
Freeing room and waiting out a lease each take minutes, so the supply looks at the workspace again after either, and hands nothing to one whose backups were sent elsewhere or turned off meanwhile (`NOT_AWAITING`): its own write names Imbue Cloud, and would undo that choice.
A platform runs it under the account the workspace is in, one supply at a time for a workspace (`oneSupplyAtATime`).

`backupCredentialsToMirror` is for a platform whose feed mirrors a workspace's backup credentials into its record.
The desktop's backend does that in its record sync, with no window open, so the desktop's adapter does not call it.

`workspace.backupService` is what a page changes a workspace's backups through: `configure`, `disable`, `setVerification`, and the update of the backup software.
A change the workspace took has ended by the time it is handed out, and what the workspace then does is read from its backup state.
The desktop's adapter tells the backend of a verification flag the workspace took (`POST /ui/api/workspaces/<id>/backup-verification/written`): the backend may hold an older flag it queued while the workspace was stopped, and would otherwise write that one over it.
A backend that could not be told does not fail the change.
It also asks the workspace for a backup now (`startRun`) and sets how often it takes one (`setInterval`), each the shared method on every platform.
`models/backupState.ts` words that state for the pages: the Backup page, the backup history page and the workspace's card.

The state says how the workspace's backup runs stand (`runs`) and how often it backs up (`settings`), which `parseBackupState` reads leniently: a state without them, or with a run state this build does not know, is a state with no run status.
Four more shared methods ask a running workspace about its backups.

| Method | What it does |
|---|---|
| `startBackupRun` | Asks for a backup now. How it ended is read from `runs` afterwards |
| `writeBackupSettings` | Sets how long after one backup the workspace starts the next |
| `readBackupSnapshots` | Lists the backups at the destination in use, newest first |
| `startBackupExport` | Has the workspace reserve a download of one backup, and answers where it is fetched |

A workspace refuses each under a code, always with a 4xx that is not a 404: `routes.call` reads a refusal's code from those alone.

`workspace.backupBrowser` (`workspace/backupBrowser.ts`) is what a page lists a workspace's backups and downloads one through.

| Method | The web | The desktop |
|---|---|---|
| `list` | `listBackupsThroughRoutes`, which cuts the page asked for from the workspace's whole list | The same for a workspace that serves `backups.snapshots.read` and answers; the local backend's listing for any other, which runs restic on this computer |
| `download` | `startBackupExport`, then `FRAME`: an address at the workspace's shell, which a frame of the page loads so that the browser saves the file as it arrives | `FILE`: the local backend's export |

`downloadSnapshotExport` in `models/backups.ts` carries out whichever a platform answers.
The backups at a workspace's previous destinations are read by the computer client alone, behind `hasBackupServiceCheck`.

A listing from whoever knows the workspace's record also says what that record means for its backup credentials: `is_restorable_from_this_device_only` and `is_master_password_needed_for_own_storage`.
The local backend's listing answers both, and the web's adds the second ("A workspace's backups", under "The web adapter").
A listing a workspace gave through the desktop's routes carries neither, so the Backup page's model (`BackupSettingsModel`) asks the computer for them with a listing of its own, without holding the list back.

## How current a window's reading is

The workspace is the source of truth for its update state and its backup state, and a window keeps nothing of either beyond what it last read.
`workspace/readings.ts` is `platform.workspace.readings`, which `workspace/updateTracker.ts` implements for every workspace it reads.

| Moment | What makes it happen |
|---|---|
| The window regains focus or becomes visible | `readings.refreshAll()`, which `models/readingMoments.ts` calls |
| The window itself acted on the workspace | `readings.refresh(id)`, which the platform's client calls after its own action, a start or a restart of the workspace's machine included, and the Backup page's controller calls when a backup task the backend ran for it ends |
| Every thirty seconds for the workspace whose settings page is open | `readings.watch(id)`, held while the page is mounted |
| Every thirty seconds for a workspace that is setting up its backups | The tracker, from the state it last read |
| Every thirty seconds for a workspace that is taking a backup | The tracker, from the state it last read (`runs.state` is `RUNNING`) |
| Every five seconds, for at most ten minutes, while a backup the Backup page asked for has yet to end | `readings.refresh(id)`, which the page's model calls after "Back up now" (`backUpNow` in `models/backups.ts`) |
| Every twenty seconds for a workspace that says an update is running | The tracker, from the state it last read, which asks for the update state alone |
| Every five minutes otherwise | The tracker's sweep |

Every other read is the workspace's status, its update state and its backup state.
A workspace cannot say by itself that its update moved on, which is why it is asked while one runs, and it is read whole as soon as it says the run is over.
The status carries no counter of changes, and no lock in the browser keeps two windows apart.
A control that is stale is harmless: the workspace answers that the thing is already running, or that the backup lease is held, and the window corrects itself from that answer.

The list of a workspace's backups is no part of a reading: a page that shows it reads it when it opens, and again when a reading's `runs.last_success_at` has moved since (`followRuns` of the page's model in `models/backups.ts`, which the page calls after each redraw).
The Backup page also reads again a listing the workspace did not answer, once a reading says the workspace answers again: where the list is read from the workspace alone, the page draws nothing else of such a workspace and has no control that would ask again.
An interval the Backup page has asked for is shown in its select until a reading names another interval than the one that change replaced (`followSettings` of the same model), so the select does not return to the old interval between the write and the read that follows it.

A workspace that stops answering keeps the backup reading it last gave, and the reading says so: `backupsOf(id).isCurrent` is whether the last read of its backups was answered.
A page takes nothing that goes on now from a reading that is not current: it shows no setup as under way from one, it names no backup task as running from one, its notice of backups that are not running names neither storage being got nor the time of the next try, and it shows the verification flag the computer client's check answers in place of the reading's.

The tracker also supplies the storage of a workspace it reads as awaiting it, without anyone asking, where the platform hands it a way to (`UpdateTrackerDeps.supplyStorage`).
A supply that left the workspace without storage is kept with the reading (`backupsOf(id).storageSupplyFailure`), so a page can say that the plan has no room, or that the account has to sign in again.
The tracker begins no supply while one is under way, nor within five minutes of the end of one (`STORAGE_SUPPLY_RETRY_AFTER_MS`), and an attempt a page made counts as the window's own (`countingSupplies`).
That rest lasts until the workspace holds storage that works, or backs up somewhere else: a setup that is under way may still end without storage.
An attempt that left the workspace without storage moves the workspace's next five-minute sweep to the end of that rest, so the next attempt follows it by five minutes and not by the sweep after; a read that is due sooner is left when it was due.

On the web the tracker's reads are also what the mirror of a workspace's backup credentials hangs on: the web's routes hand on each answer a workspace gives of its backup state (see "The web adapter").

## A workspace's pages in Settings

`workspace/settingsOptions.ts` is what the pages of a workspace of the user's own are drawn from: General, Sharing, Backup, Updates and Suggestions, and the titlebar's Share.
It is `platform.workspace.settings.options`, and every platform answers it.
The fields only the user's computer knows are optional in it (the SSH command, the accounts signed in on the computer, the state of the machine's provider), and a view offers what they are for behind `hasComputer`.
The web answers it from the workspace's record, the account signed in to the browser and constants a backend test holds to the desktop's (`web/workspace/settingsOptions.ts`), and waits on no workspace: the apps a workspace can share come with the read of its sharing.
For a workspace that is not on a machine of Imbue Cloud's the web also says where it runs (`run_on_other_device`: the computer, or a cloud account of the user's own), and General then offers neither the machine's size nor the workspace's removal and says both are done from the desktop app.
Linking a workspace to another account stays on the computer client (`computer.workspaceSettings.linkAccount`).

## How a model takes its clients

A model that sends requests is given a `PlatformAdapter`, and defaults to `getPlatform()`.

| The model is built with | It takes the adapter as |
|---|---|
| An options bag | The bag's `platform?: PlatformAdapter` |
| Constructor arguments | An argument `platform: PlatformAdapter = getPlatform()` |
| A `LifecycleDeps` | `deps.platform` |

A model reads the client it needs from the adapter.
A model that reads every failure as `null` writes `result.ok ? result.body : null`.
`outcomeOf(result)` gives a result as the `RequestOutcome` the readers in `models/errors.ts` take.

## A workspace's own routes

`workspace/routes.ts` is the one caller of a workspace's own routes (`/api/workspace/...`), and it is on the adapter as `platform.workspace.routes`.
A shared method sends every request through `routes.call`, and reads the five answers it can give (`WorkspaceRouteReach`).
A 404 from the route of an operation the kept status names says the status is stale: the workspace is asked for it afresh, and the call answers from that as `NEWER_WORKSPACE`, `NOT_REACHED`, `FAILED` when the workspace still names the operation, or `NOT_SERVED` when it no longer does.
A workspace that was not reached because what carries the request refused this client's own login is told apart (`isLoginLapsed` on a status read and on a call, and the way `LOGIN_LAPSED` of `pathFor`): nothing is known to be wrong with the workspace, and a page offers what reconnects the client.
`workspace/refusals.ts` holds the answers a shared method gives when it sent nothing, in the shape a page reads a refusal in.

The desktop's backend reads the same status in Python, and the two give the same reading of every answer: `workspace-status-cases.json` holds the cases, which `workspace/statusCases.test.ts` runs through `routes.status()` and `workspace_status_cases_test.py` through the backend's reader.
A schema or a compatibility number that is no whole number is a shape the reader cannot read, and reads as too new.
A 200 or a 404 that is no status is a workspace from before the routes, and any other answer is a workspace that was not reached.
A status keeps the workspace's account of its initial data (`initialData`), with the state as the workspace gave it: a state this build does not know leaves the status readable, and is one that is not `APPLIED`.

A workspace whose compatibility number is higher than this build knows is answered `NEWER_WORKSPACE` by every call, and nothing is sent to it.
A workspace once read as too new stays so while its status goes unanswered, until a status that this build knows is read of it (`WorkspaceStatusRead.isTooNew`).
Such a refusal (`newerWorkspaceFailure`) carries the code `NEWER_WORKSPACE` and a sentence that ends on how this platform's client gets current (`routes.gettingCurrent`).
An installed app is told to update, and its refusal carries the remedy `UPDATE_APP`, which a page turns into "Update Imbue Studio" where the app updates itself (`remedyActions`, `updateAppActions`).
A page a server serves is told to reload, and its refusal carries no remedy.
A method must never take an older path for such a workspace.
What carries a request may refuse such a workspace before this caller knows of it, as the desktop's backend does at its pass-through: a platform's `CarrierAnswerReader` answers `CARRIER_REFUSED_NEWER_WORKSPACE` for that refusal, and the call reads as `NEWER_WORKSPACE`.

## Update rows

A workspace says what its update is doing, and a client decides whether an update is on offer.

The workspace's update read (`update.read`) answers its own account of its updates, worked out when it is asked.

| The account says | In |
|---|---|
| What a run is doing: idle, starting, running, waiting, applying, finishing or stalled | `activity` |
| The run on show, with what the user dismissed left out | `run` |
| A start that was accepted and made no chat | `start_failure` |
| The armed schedule, with the window it may next start in | `schedule` |
| Whether a sign-in is needed, and whether the channel's version is skipped | `needs_sign_in`, `is_update_skipped` |
| Whether the update is about to be armed with nobody asking | `will_self_arm` |
| What a client may ask next | `allowed_actions` |
| The version the workspace is on, and the one its release channel is on | `installed_version`, `channel_version` |
| When it was worked out, by the workspace's clock | `as_of` |

Every client that asks is told the same, whichever of them started the run and however long ago its window opened.
Every write of the update routes answers with the account as the write left it (`state`), so a client reads nothing again after a write.
Of two accounts the one with the later `as_of` is the newer, and a client never puts an older one over it: a read that a write overtook is dropped.

What a client works out is availability.
It compares the version the workspace is on with the version its release channel is on, against two release floors (`SECURITY_FLOOR_VERSION` and `OLDEST_IN_PLACE_UPDATABLE_VERSION` in `workspace/updateRow.ts`).
A rule about a run ships with the template, so a mistake in one is fixed by a template release.
The floors say which workspaces must take a release, and a workspace that is behind has by definition not taken the release that would tell it so, which is why availability stays with the client, which is always current.
A client offers the update whenever it sees a newer version, whatever the workspace last said it would take: the workspace's own refusal of the start is the last word.
Arming a schedule and the two dismissals go by `allowed_actions`.
A cancel is sent whatever the account says, and a skip whenever it names the channel's version: the workspace answers each for itself.

| File | What it holds |
|---|---|
| `workspace/updateRecords.ts` | The account as a client reads it (`parseUpdateState`), its vocabulary, and how `minds-v*` versions order |
| `workspace/updateRow.ts` | The floors, the detection (`deriveUpdateDetection`), and `composeUpdateRow`, which puts the account, the detection and what only this client knows into the row every surface draws |
| `workspace/updateTracker.ts` | What each workspace last said, the reads that keep that current, and the update actions |
| `workspace/machineUpdateRow.ts` | The machine's part of a row: what the workspace's machine says of its own software (below) |

The tracker is `platform.workspace.updates.rows`, and the updates store holds what it composes.
With each read of a workspace's update state it reads the workspace's backup state, which says whether the workspace has backups to fall back on.
The desktop's backend classifies a workspace on an older template by the same rules, in Python, against the app's own build as the ceiling where the tracker takes the version the workspace's channel is on: `update-version-cases.json` holds the cases of the detection and of the `minds-v*` version rules, which `workspace/updateRow.test.ts` and `workspace/updateRecords.test.ts` run through this module's rules and `update_version_cases_test.py` through the backend's.

| A workspace | Its account comes from | Its update actions go to |
|---|---|---|
| Holds its own update settings | The tracker's reads of `update.read`, and the answer of each write | The tracker, through the workspace's routes |
| On an older template (the desktop only) | The backend's frame, which hands it over in the shape `update.read` answers, with the availability the backend's sweep worked out | The backend's handlers |

Which of the two a workspace is comes from the platform's own source of facts (`rows.setFacts`): on the desktop the backend's `workspace_update_facts` frame, where a workspace with no `row_state` is one the tracker reads.
At the moments it reads by itself the tracker reads nothing while the page is hidden or nobody listens; the read that follows an action on a workspace (`readings.refresh`) is made either way.
A workspace the tracker reads has no row until a read of it has ended; one that did not answer then reads as unknown, and one that is too new for this build reads as unknown for the reason `NEWER_WORKSPACE`, which the surfaces word.

What a window adds to a workspace's account is what the workspace cannot know.

| What the window knows | What the row shows |
|---|---|
| It sent a start that the workspace has not answered yet | Starting |
| The update it asked for never reached the workspace, or the workspace refused it: the machine would not start, the workspace could not be reached or is too new | Why the update did not start, until a run is under way or the user puts it away |
| The workspace did not answer its last read | The row it last gave, marked as not current (`is_workspace_readable`) |
| The platform's own source says an apply is under way (`is_applying` of the facts), which takes the workspace's services down | Applying, from the moment that source says so until the workspace has answered since. The workspace is read when the source stops saying so |

A lapsed login of the window is the window's own trouble and leaves nothing on a row.
Nor does a start refused before anything is sent, for a run the row already holds or for a machine restarting onto a new kernel: the press is answered, and the row already shows the run or the restart.
The tracker tells its platform of each run a workspace says is under way, once its chat exists (`UpdateTrackerDeps.onRunUnderWay`): the desktop tells its backend, which holds recovery back while the update applies.

**The machine's part of a row.**
A row's `machine` is what the workspace's machine says of the software it runs for its owner, beside `kernel` (`specs/web-desktop-consolidation/phase_10_machine_update.md`, section 4.9): the version of that software (`installed_version`), what its updater is doing (`activity`), how its last update ended and why (`last_outcome`, `last_reason`), each in the machine's own words, and the end of what that update printed (`last_log_tail`).
No backend composes it: the tracker makes it from what the machine answered the read of its update (`machine.update.read`), so `platform/feed/messages.ts` adds the member to the row the backend's model describes.
The workspace's own update asks the machine to update, as its first step, so an owner sees one update, the workspace's, and nothing of the machine's is started, followed or put away from a client.

The tracker reads a workspace's machine with each read of everything of the workspace, and at no other moment: nothing polls a machine, and nothing is read of one while the page is hidden.
It asks the machine client for the status it keeps of the machine's doorway (`doorway.keptStatus`), and sends the read only when that status names `update`.

| What the tracker finds | The row's `machine` |
|---|---|
| A status that names `update`, and an answer to the read | What the machine answered |
| A status that names no `update`: the user's own computer, a machine from before machines updated their own software | Null |
| A machine that runs no doorway, a status that could not be asked for, or a read that was not answered | What it was before, which is null until a read has been answered |
| A workspace too new for this build, whose machine is not read | What it was before. The Updates page draws nothing of such a workspace but why nothing is known of it |
| A workspace whose row the platform's own source hands over, whose machine is not read | Null |

The read is not waited for, so a machine that does not answer holds no workspace's row back.
`models/updateSurfaces.ts` words the two lines the Updates page draws from the member, under the workspace's own version (`machineSoftwareLinesFor`): the version of the machine's software, and, while `last_outcome` is a word other than `UPDATED`, that its last update did not apply, with `last_log_tail` behind "See details".
A last update the machine ended because it already ran a later version than it was asked for (`last_outcome` of `FAILED` with `last_reason` of `NOT_NEWER`) is not one that did not apply: its workspace's template names an earlier version than the machine runs.
A machine names no outcome while an update of it is under way, so the second line goes when a later update begins, and stays gone when it applies.
An update that stopped part-way has no outcome either, and the machine says `STALLED` of it (the row's `activity`): the second line is drawn for it as for one that ended, and no other word beside a missing outcome draws it.

Three of a workspace's update settings are its own, which its owner sets on the Updates page: its own answer on auto-update, and its own quiet hours, which are set apart from that answer (`workspace/heldSettings.ts`).
`heldSettings.setOwnUpdateSettings` names only what it is given: the answer (`workspace/ownAutoUpdate.ts`), or both hours, null for both to go back to the account's (`workspace/ownQuietHours.ts`).
A write of the account's settings (`heldSettings.write`) leaves all three out: the workspace's route keeps the stored value of one a request leaves out, so no client wipes an answer the owner gave in another, and neither of the owner's two writes undoes the other.
The row names the quiet hours in force for the workspace, its own or else the account's, and whether they are its own (`quiet_hours`, null for a workspace that holds no update settings).
The one exception is a workspace that holds no update settings yet: its first write carries what its client kept for it before workspaces held these (`own_auto_update`, `own_window_start_hour` and `own_window_end_hour` of the source, all null on a platform that kept none).
The update settings are sent with every write, also to a workspace that holds them as they are, which the write then reports as unchanged: the workspace's route puts its own update dispatcher back on the cron line with each write, which a desktop from before the routes points at the dispatcher it ships (`CLEANUP:` in `heldSettings.ts`).
The release channel is the workspace's own too, once it holds one.
A write of the account's settings sends back the channel the workspace holds, and gives a workspace that holds no settings the channel the client is on.
The owner moves a workspace to another channel on its Updates page (`heldSettings.setChannel`, through `workspace/releaseChannel.ts`, which both adapters call), and the row names the channel the workspace follows (`release_channel`, null for a workspace that holds no update settings).
What a page is told of any of these writes, of the channel, the workspace's own auto-update setting or its own quiet hours, is one rule, `resultOfUpdateSettingsWrite` in `workspace/updateSettingsWrite.ts`.
Before it answers the page, that rule hands the tracker the account the workspace answered the write with (`takeWritten`), so the row names what the write left by the time the page hears that it ended.
A workspace moved to a channel whose version is older than its own stays where it is: it arms an update only to a version it is behind.
A write that changed the update settings a workspace held is followed by a read of its row, whoever asked for the write: the tracker reads after the write it makes when the account's settings move, and a platform hands its pages `tracker.readingAfterWrites(heldSettings)`.
A workspace the tracker reads as holding none is written them and read once more a minute and a half later, when it has had time to read its channel's version.

## Capabilities

`capabilities.ts` is what a platform can do, as named booleans.
A view or a model asks for the capability its feature needs before it offers or does the thing, and never asks which platform it is on.
`specs/web-desktop-consolidation/phase_5_web_build.md`, section 4.4, lists what each one hides, and `phase_5_web_backups.md`, section 4.7, the two that hide what a platform cannot do with backups.

```ts
const capabilities = getPlatform().capabilities;
return capabilities.hasBackupRestore ? restoreButton(snapshot) : null;
```

A page that only some platforms have names its capability in the route table (`needs` in `router.ts`), and on a platform without it the path is no route at all.
Five capabilities are the web's alone.
`hasCreateChannelChoice`: the release channel a new workspace is created on is the client's to choose, in Settings, through `lifecycle.creation.channelChoice`, which is null where the build decides.
`hasKeyRememberChoice`: an account's key is held only until the page is closed unless the user asks for it to be remembered, so a form that enters a master password offers "Remember on this device".
`hasAccountChoicePage`: the account a page is for is changed on the connector's sign-in page, which the account menu's "Switch account..." links to (`account.sessions.chooseAccountUrl`, "" on a platform that moves a window among its accounts in place).
`hasAccountReportingChoice`: whether the client reports its errors is the signed-in account's own choice, read and changed through `account.reportingChoice`, which is null where the choice belongs to the app's own settings (see "Error reports").
`hasDesktopDownloadPage`: the desktop app is downloaded from the connector's download page, which the titlebar's "Download the app" opens in a tab of its own (`account.sessions.desktopDownloadUrl`, "" on a platform that is the desktop app's own).
One capability both platforms have, and a web build may lack.
`hasBugReports`: a bug report can be filed by hand, which every way into the report form asks for: the titlebar's bug button, the phone bar's More menu, the `/help` route, an error's "Report a bug", the recovery card's "Report a problem", and a workspace frame's own ask.
A desktop always has it, and the web has it in a build that names where its tier reports to (see "Bug reports").
A workspace's frame is told the same (`opensHelp` of `minds:embedder-capabilities`), so a workspace's own pages show their "Report a bug" only where the form opens.
A capability says what the platform can do; what can be done with one workspace stays in the stores.
The places that ask `electronBridge` about the Electron shell (its window controls, its file picker, its relaunch) keep asking it.

## The computer client may be missing

`platform.computer` is null on a platform with no computer of the user's behind it, so nothing outside `src/platform` may assume it.
Code outside this directory takes the client behind the capability that hides its feature, with one of two functions in `adapter.ts`.

| Function | What it answers | For |
|---|---|---|
| `askComputer(platform, capability, ask)` | What `ask` answers, or the result of a request nobody answered where the platform lacks the capability | A call that answers a result, which every caller already reads when it fails |
| `computerFor(platform, capability)` | The client, or null where the platform lacks the capability | A call that answers something else (a stream, a file, an address), with the caller's own branch for null |

```ts
const result = await askComputer(this.platform, "hasComputer", (computer) =>
  computer.appSettings.get(this.accountId),
);
```

The capability named is the one that hides the feature: `hasLocalProviders` for cloud accounts, `hasBackupRestore` for a restore, `hasBackupServiceCheck` for the check of a workspace's backup service, `hasComputer` for what no narrower capability covers.
A view hides the feature behind the same capability, so the branch for a missing client is one a user does not reach; it is there so that a page reached anyway draws without throwing and sends nothing.
`requireComputer` is for this directory and the tests.

## A workspace's addresses

`workspace/addresses.ts` is the one place that knows where a workspace's own interface is reached, and no module outside this directory writes or parses such an address.

| Method | What it answers |
|---|---|
| `entryUrl(id)` | The address that enters the workspace, which a page names as where to go back to |
| `tabUrl(id)` | The address that opens the workspace in a browser tab of its own |
| `frameUrl(id, soloWindowId, isSoloReopened)` | What the workspace's frame loads |
| `sharedFrameUrl(link)` | What the frame of a workspace shared with the account loads to show the share at `link` |
| `appUrl(id, label)` | Where one of the workspace's apps is reached, or null |
| `isFrameOrigin(origin)` | Whether a page at that origin may be what an owned workspace's frame holds |
| `workspaceIdOf(address)` | The workspace an entry, frame or app address reaches, or null |

The desktop's implementation (`desktop/workspace/addresses.ts`) is the local forward's: `/goto/<id>/`, the bridge the frame goes through, and the `<label>.<id>.localhost` origins.
It reads the forward's origin from the state the page was served with.
A workspace shared with the account is framed at its share address, which the stores carry, on every platform.
On the web every address a frame loads, a shared one included, also names the page's account (`web/workspace/expectedUser.ts`): every account a browser signs in to shares the partition a frame's session cookie is kept in, so the workspace's share gateway signs the frame in again when its session there is another account's.

## An account's plan

`account/plan.ts` is `platform.account.plan` on every platform: the plan an account is on and what it has used of it, in the shape the accounts page draws.
`account/planView.ts` words the section, and nothing else in the app does.

| What is read | From | What it gives |
|---|---|---|
| The account's answer | `connector.plan.get()` (`GET /account`) | The plan, its limits, and the usage |
| The backup store's count | `connector.plan.backupUsage()` (`GET /backups/usage`) | The bytes the account's backups hold and the limit on them, which replace the account answer's: the store counts every upload, and a cleanup of the backups measures against it. A store that did not answer leaves the account's own figures |
| The platform's own part | `AccountPlanDeps.context` | How a cleanup of the account's backups stands, and the privacy policy the plan choice links to. A platform that gives none answers no cleanup and no link |

The three are read at once.
The desktop reads the two connector answers through the account's pass-through, and its own part from the local backend (`GET /ui/api/accounts/<id>/plan-context`), which runs the cleanups.
The web reads the account's answer from the connector for the page that shows it, and has no part of its own.
Its session (`web/account/session.ts`) asks only who is signed in (`GET /accounts/api/me`), on every poll of its feed: the account's answer is put together from several services, and a read of the session does not wait for it.
The create form's options name the account from the session too, and ask who is signed in only on a page that has not yet read it.
An account's answer that names another account than the page was opened for is a session that changed hands, which a read of the session then finds.

A connector that did not answer the account leaves `plan_view` null beside a `failure`, whose kind is the one every read of an account's state on the connector is given (`connectorReadFailureKindOf`), so the card words a failed plan and failed notification settings alike.
Two failures are answered as failed results instead, since they say nothing about the account: a request nothing answered, and the refusal of the client's own login by what carries its requests.
An account with no session with the connector (the device's own) is not asked about, and reads as not signed in.

## An account's profile

`account/profile.ts` is `platform.account.profile` on every platform: the three changes to an account's own display name and profile picture (`specs/account-settings-and-providers/spec.md`).
Each is one write of the connector client's `profile` group (`connector/profile.ts`), and answers the account's identity record as the connector then holds it.

| Method | The connector route |
|---|---|
| `setDisplayName(accountId, displayName)` | `PUT /accounts/api/profile`; null clears the name |
| `setPicture(accountId, picture)` | `PUT /accounts/api/profile/picture`, the image's bytes as the body |
| `removePicture(accountId)` | `DELETE /accounts/api/profile/picture` |

The picture's bytes go through the fetcher itself and not through the typed API, which sends every body as text.
The connector takes a small image and resizes none, so the page prepares what it sends (`models/profilePicture.ts`), and the group holds the two limits the connector enforces.

A platform hands the group how the connector is reached as an account, and `identityChanged`, which it starts after a change that succeeded and does not wait for: the change is saved, and the page shows the record it answered.

| | The desktop | The web |
|---|---|---|
| The connector | The account's pass-through | The tab's own call, for the one signed-in account |
| `identityChanged` | `POST /ui/api/accounts/<user_id>/identity/refresh`: the backend holds an account's name and picture as the plugin's session file has them, and reads them again | A refresh of the feed, whose poll reads the session |
| An account with no session with the connector | A failure every reader of a connector failure reads as not signed in, with nothing sent | The same, for any account but the session's |

Either way the account's new name and picture reach the page in its accounts frame, whose entries carry `display_name` and `profile_picture_url`.

## An account's master password

`account/masterPassword.ts` is `platform.account.masterPassword` on every platform: the one interface for an account's master password, which is optional (`specs/master-password/spec.md`).
Every method names the account.

| Method | Answers |
|---|---|
| `read(accountId)` | `NOT_SET`, `SET` with what stands in the way of removing it, `LOCKED`, or `REMOVED_ELSEWHERE` (the platform knows the account to have a master password, and Imbue Studio's servers answer that it has none) |
| `set(accountId, password)` | Done, or why not |
| `change(accountId, newPassword)` | Done, or why not |
| `remove(accountId)` | Done, or what stands in the way |
| `unlock(accountId, password, isRemembered)` | Done, or why not |
| `confirmRemoval(accountId)` | Done, or why not: the platform follows the answer that the master password was removed, which it never does by itself |

Every method answers a `MasterPasswordResult`: what was asked for, or a refusal, and it never rejects.
A write answers nothing beyond having been done, and a page reads the status again after one.
A refusal is a kind and a sentence fit to show (`MasterPasswordRefusal`), in one vocabulary on both platforms: `PASSWORD_TOO_SHORT`, `WRONG_PASSWORD`, `LOCKED`, `KEY_NOT_CURRENT`, `ALREADY_SET`, `NOT_SET`, `REMOVAL_BLOCKED` (with what stands in the way), `BLOBS_KEPT_CHANGING`, `DEFAULT_KEY_UNAVAILABLE`, `DAMAGED_KEY_BUNDLE` and `REQUEST_FAILED` (with the failed request, for the readers in `models/errors.ts`).

| | The desktop | The web |
|---|---|---|
| Who carries an operation out | The local backend, at `/ui/api/accounts/<user_id>/master-password` and its `/set`, `/change`, `/remove`, `/unlock` and `/confirm-removal` (`desktop/account/masterPassword.ts`) | The tab, at the connector, for the one signed-in account (`web/account/masterPassword.ts` over `web/account/dataKey.ts`) |
| The sentence of a refusal | The backend's | The tab's own (`web/account/masterPassword.ts`) |
| What stands in the way of a removal is named | By the connection's alias and the workspace's name | A workspace by its record's name, and a document by its kind and id: the web holds no name for a connection |
| An Imbue Cloud record that holds the keys of the user's own backup storage stands in the way | Read from this device's copy of the record, and from the connector's listing when the removal is asked for | Read from the connector's listing, each part opened with the key the tab holds |
| `isRemembered` | Not read: the backend keeps an account's key on the device | Keeps a copy of the key in IndexedDB, and drops the copy it kept when false |
| An account other than the signed-in one | Any account signed in to the app | Refused as a failed request, with nothing sent |

A refusal the backend gains is one `KIND_BY_BACKEND_REFUSAL` in the desktop's file lacks, which fails the build.

**The question backups raise.**
Backing up a workspace that is not on Imbue Cloud, under an account that has no master password, raises the question of setting one: the workspace's backup credentials would stay on the user's computer.
The create form and the template create page ask it of a create with backups, in a dialog (`views/components/BackupsQuestionDialog.ts`), and the first run as a step of its own, from what the form's options say of the account (`is_master_password_set` and `is_master_password_declined_for_local_backups`, which a platform that creates on Imbue Cloud alone leaves out).
The Backup page asks it in the same dialog of backups that are turned on later: before it saves a destination for a workspace that has none, when the workspace's backup listing says so (`is_master_password_question_raised_by_enabling`, read by `BackupSettingsModel`).
One model holds the question for all of them (`models/masterPassword.ts`, `BackupsQuestionModel`), and whatever asked goes on once it is answered.
"Set master password" goes through `masterPassword.set`, and "Not now" through `computer.masterPasswordQuestion.declineLocalBackups(accountId)`, which records the answer on the user's computer, so that the account is not asked there again.
Putting the dialog away creates nothing and turns nothing on.
The desktop's backend holds every create to the same rule, and refuses one whose account has yet to answer with the code `master_password_required`, which those pages answer by asking.

**Storage of the user's own, on the create form.**
A create on Imbue Cloud under an account that has no master password may not send its backups to storage of the user's own: the workspace's record would carry that storage's keys under a key Imbue Cloud can derive (`isOwnStorageHeldForMasterPassword` in `models/create.ts`).
The create form draws that backup provider disabled, and says under the select that it needs a master password and where one is set.
A compute picked after the provider leaves the provider chosen, so a submit that still names it is refused on the form, which opens its advanced view on the select.
The desktop's backend refuses such a create too, with a `400` that names `backup_provider`.

## The web's account code

`web/account` is the library the web adapter's account client is built on.
It takes how it reaches the connector as a fetcher, and uses nothing of the desktop's.

| File | What it gives |
|---|---|
| `dataKey.ts` | `createDataKeyStore(fetcher)`: the account's data key in the tab and on the device, and unlocking with, setting, changing and removing the master password (see "The account's key in the tab") |
| `rekey.ts` | The request that changes an account's data key (`POST /sync/rekey`), built from the connector's listing of the account's sealed blobs, and what in that listing stands in the way of removing a master password |
| `masterPassword.ts` | `createWebMasterPassword(deps)`: the `masterPassword` group over the data key store, with each refusal's sentence |
| `workspaceRecords.ts` | `createWebWorkspaceRecords(fetcher, dataKey, sealingKey, hooks)`: the account's records, a record's decrypted secrets, `applyChange`, `retire`, and `isBareRecord`, which tells the record a lease writes |
| `recordChanges.ts` | The rules by which a record is written: a change is the fields it names and a list of actions on the encrypted part. The sealing rule (`isRecordPartSealable`) says whether a client may write a record's encrypted part at all |
| `recordSecrets.ts`, `secretbox.ts`, `sshKey.ts` | A record's encrypted part, the encryption beneath it with a data key's check value, and a workspace's SSH key |
| `backupMirror.ts` | `createBackupMirror(deps)`: brings a record up to date with the backup credentials its workspace says it uses |
| `settingsDocument.ts` | `createWebSettingsDocument(fetcher)`: the account's settings document, read as its settings with each default, and written as a change merged onto the document as stored |
| `heldSettings.ts` | What a workspace should hold of the account's settings: when it is opened (`createWebHeldSettings`), and when it is created (`initialUpdateSettingsOf`) |

**The account's key in the tab.**
An account has one of two keys, and the tab holds the one it has.

| The account | Its key | Where the tab keeps it |
|---|---|---|
| Has no master password (the connector stores no bundle) | The default key, which the connector derives and answers to the account's signed-in owner (`GET /sync/default-key`) | `sessionStorage`, marked as the default key, and never among the keys the device remembers |
| Has a master password (the connector stores a bundle) | A random key, which the bundle wraps under the password | `sessionStorage`, naming the bundle it came from by its wrapped key, and IndexedDB as well when the user asked for it to be remembered |

A kept key is handed out only while it is the account's, which `isHeldKeyCurrent` judges from the bundle the connector stores now.

| The connector stores | The tab or the device holds | The key is |
|---|---|---|
| No bundle | The default key | Current |
| No bundle | The key of a bundle, or nothing in a browser that has seen a bundle for the account | Kept, and handed out for nothing: the account's master password was removed elsewhere, which its owner has yet to confirm (below) |
| A bundle that carries a key check value | A key with that check value, whatever bundle it names | Current, so a password changed elsewhere asks nobody who holds the key |
| A bundle that carries a key check value | Any other key, the default key included | Dropped: the account is locked here |
| A bundle that carries none (a desktop from before the check value stored it) | A key that names this bundle's wrapped key | Current |
| A bundle that carries none | A key that names another bundle, or none | Dropped |

A key check value is `HMAC-SHA256` under the key of the text `imbue-studio/data-key-check/v1` (`keyCheckOf` in `secretbox.ts`).
The judgement is made when the page loads (`loadForAccount`, which also reads the default key again), before a master password is changed or removed, and before a change to a record that acts on its encrypted part is sealed (`SealingKey`), where a default key the tab already holds is not read again.
A create makes no such judgement itself: it seals under the key the tab holds, with nothing read (`heldSealingKeyFor`), and leaves the judgement to the connector, which refuses a claim that names another key than the account's.

**A master password the connector no longer stores.**
The connector is the one party a master password keeps out, so its answer that an account has none is not followed by itself.
The browser notes, in `localStorage`, each account it has seen a stored bundle for (`minds-web-master-password-seen:<user id>`, which holds no secret).
A key the device remembers for an account says the same as its note.
When the connector stores none for such an account, `loadForAccount` answers `REMOVED_ELSEWHERE`: the tab keeps the key it holds and the one the device remembers, reads and holds no default key, and hands out no key to read or to seal with (`heldKeyFor`, `heldSealingKeyFor`, `sealingKeyFor`).
A bundle that is stored again ends that with nothing lost.
`confirmRemoval` ends it otherwise: it reads the default key, then drops the kept keys and the note and holds that key, and drops nothing where the default key could not be read.
So does a set from the account's card in a tab that was open when the bundle went: `setPassword` tries the key the tab kept after the default key, so what the master password before protected is sealed under the new key.
A browser that removes the master password itself drops the note with it.

An operator can replace the secret the connector derives every default key from, which replaces the default key under an open tab.
The connector then seals each part under the previous default key again itself, and raises that record's revision, so the tab's only part is to read the key again, with `loadForAccount`:

- A write or a claim the connector refuses for the key it names (`key_not_current`) has the tab read its key again, as below. Where the tab then holds another default key (`isDefaultKeyReplaced`), the write or the claim is made once more under it.
- A part the tab's default key does not open has the key read again before the part is called unreadable (`defaultKeyReadAgain` of `RecordKeyHooks`). One read serves a part until its record's revision moves: a part that still does not open is under the previous default key until the connector's sweep has reached it, and is left as stored.

| Operation | What the tab sends |
|---|---|
| Unlock | Nothing, unless the stored bundle carries no check value: it is then stored again with the value added, on the condition that it is still the stored one (`PUT /sync/bundle?if_wrapped_dek=`) |
| Set | One rekey that stores the bundle of a new random key and, under it, every sealed blob the set may open, expecting no bundle |
| Change | The held key wrapped under the new password, with the same check value, on the condition that the stored bundle is the one the key was judged by |
| Remove | One rekey that stores every sealed blob under the default key and leaves no bundle, sent only when the listing holds nothing a master password alone may protect |

A rekey names the key its blobs are sealed under (`sealing_key_check`): the key of the bundle a set stores, and the default key of a removal, which is read from the connector for each request and never taken from what the tab holds.
A set opens the parts of the account's Imbue Cloud records with the default key, which it reads from the connector for each request as well and never takes from what the tab holds either.
It tries the default key on nothing else (`defaultKeyForImbueCloudParts` of `RekeyKeys`): the connector derives that key, so a document's payload or the part of another record that is under it is the connector's making, and is left as stored, as is the part of an Imbue Cloud record that names another provider as the one it was sealed for.
A key the tab kept from a master password the connector no longer stores is tried on every blob.
A rekey is built from `GET /sync/sealed-blobs` and built again when the connector answers `blobs_changed` or `key_not_current`, `REKEY_REBUILD_LIMIT` times.
A removal still refused for its key after those answers `KEY_NOT_CURRENT`, in a sentence of its own: the tab's key is still the account's, and nothing asks for a password.
A blob no key of the tab's opens is listed with no new blob, and stays as stored.
A key is derived from a password's Unicode NFKC form (`normalizePassword` in `secretbox.ts`), so the same password unlocks however its accented and full-width characters were typed, and nothing is trimmed from it.
A new master password has at least `MASTER_PASSWORD_MIN_CODE_POINTS` Unicode code points in that form.

**What is sealed, and under which key.**
The sealing rule is one function, `isRecordPartSealable(keyState, providerKind)`: with a master password a tab seals any record's encrypted part, and with none only an Imbue Cloud record's, whose provider is `imbue_cloud` or begins with `imbue_cloud_`.
`applyChange` asks it for a change that acts on the encrypted part, and writes the fields the change names without the part where the rule excludes the record (`isEncryptedPartLeftOut`).
The mirror of a workspace's backup credentials asks it before it reads anything from the workspace.

Every write that carries a sealed blob names the key the blob was sealed under (`sealing_key_check`): a record write, and the record a create's claim carries.

| The connector refuses with | The tab |
|---|---|
| `key_not_current` | Reads the account's key state again at once, with nothing it holds taken as current. A write sealed under a default key that was replaced is made once more under the new one. Any other is reported as not made (`KEY_NOT_CURRENT`) |
| `master_password_required`, for a record write | Sends the write again without the encrypted part, so that a rename made in the same change lands, and reports that the part was left out |

In the web adapter, a check that leaves the open account locked loads the page again, which draws the gate.

**What is read, and the record a part names.**
A part is read only where the sealing rule lets one be sealed: with no master password the tab's key is one the connector derives, so the part of a record that is not an Imbue Cloud record is one no client sealed, and `secretsOf` answers null for it.
With a master password the tab tries no key but the account's own on a part.

A part names, inside what is encrypted, the record it was sealed for, in its member `sealed_for` (`recordSecrets.ts`): the account, the workspace, and the provider the workspace was on when the part was first sealed.
The connector could answer one record's part on another, so a part that names another record than the one it was found on is unreadable (`UNREADABLE_SECRETS`), and is left as stored.
A write names its record, and keeps the provider a part already names.
The part a create's claim carries is sealed before the connector has answered the workspace's id, so it names the account alone, and the write of the doorway's answer key that follows names the workspace.
`secretsOf` answers a part's own contents, without the member.
What stands in the way of a removal is judged by the provider a part names as well as by the record's own field, which the connector answers (`findRemovalBlockers`).

A record is written only through `applyChange`, which reads the record, applies the change, and builds the write again on the record the connector answers when it refuses one.
The rules are a port of `imbue/minds/desktop_client/workspace_record_changes.py`, and `record-write-cases.json` at the front end's root holds the cases both implementations run.
The actions are `SET_SSH_KEY`, `SET_HOST_ACCESS`, `SET_BACKUP_CREDENTIALS`, `ARCHIVE_BACKUP_CREDENTIALS`, `SET_DOORWAY_ANSWER_KEY` and `FILL_MISSING`.
`SET_DOORWAY_ANSWER_KEY` sets `doorway_answer_key` at the top of the encrypted part: the public half of the key the workspace's doorway signs its answers with, which the web's machine client checks them against.
No action removes backup credentials outright: the ones taken out of use move to `restic_env_archived`, a map from a repository's address to the text of its `restic.env`, since each holds the only password that opens its repository.
A repository's address is read as the Python reads it (`repositoryOfEnv` in `workspace/resticEnv.ts`, whose parser ends a line and trims a blank where Python's does).
An action is added to both implementations and to that file together: `recordChanges.test.ts` runs every case, and fails on one whose action this port has no rule for.

**The cases both implementations run.**
The account's keys, records and settings document are handled twice, here and in the desktop's backend (`imbue/minds/desktop_client`), and the files below, at the front end's root, hold the two to each other.
Each is read by a test here and by a test there.

| File | What its cases hold | Run here by | Run there by |
|---|---|---|---|
| `secrets-encryption-cases.json` | The key a password derives, the wrapped data key, a record's encrypted part, an SSH key that each implementation wrote for the other to read, the master password (below), a key's check value, and whether a kept key is the account's | `secretbox.test.ts`, `recordSecrets.test.ts`, `masterPasswordCases.test.ts` | `test_secrets_encryption_cases.py` |
| `record-write-cases.json` | The rules of one write: a stored record, a change, and the one request that must be accepted. Under `sealing_rule`, whether each action on a record's encrypted part is written, by the account's key state and the record's provider | `recordChanges.test.ts` | `workspace_record_changes_test.py` |
| `record-rewrite-cases.json` | The read-and-rewrite loop: the record read, the change, the connector's answers in order, every request sent, and how the exchange ends | `recordRewriteCases.test.ts`, through `applyChange` and `retire` over the fake connector | `record_rewrite_cases_test.py`, through the record store over its fake connector |
| `document-rewrite-cases.json` | The same loop for the account's settings document: the document read, the change, the connector's answers in order, every request sent, how the exchange ends, and the document the connector then holds | `documentRewriteCases.test.ts`, through `createWebSettingsDocument` over the fake connector | `document_rewrite_cases_test.py`, through the settings store over its fake connector |
| `rekey-cases.json` | The request that changes an account's data key: a listing of sealed blobs, the keys held, the request that must be built (with the key it names, a blob that does not open, a destroyed record, and what a set leaves as stored under the default key), and what in the listing stands in the way of a removal | `rekeyCases.test.ts` | `rekey_cases_test.py` |
| `own-storage-env-cases.json` | Whether a `restic.env` names storage of the user's own or a repository Imbue Cloud made | `platform/workspace/resticEnv.test.ts` | `own_storage_env_cases_test.py` |

The master password's cases (`master_password` in the encryption file) are a first password and a changed one that each implementation wrote for the other to read, stored bundles with the password tried on each, and passwords with whether each may be set as a new one.
A bundle a build writes carries the check value of the key it wraps.
A changed password wraps the same data key under the build's own costs and a new salt, at the epoch of the bundle before, and the password before no longer unwraps it.
Unlocking reads the costs and the salt from the bundle, leaves alone a member no build knows, and answers `WRONG_PASSWORD` for a password that is another, empty, padded with a blank, or in the other Unicode form.
It answers `DAMAGED_KEY_BUNDLE` for a bundle no password can unwrap: a member that is not base64, too short or left out, or a salt or a cost that argon2id does not take.
A new password is counted in Unicode code points, so a character outside the Basic Multilingual Plane is one.
The kept key's cases (`kept_key`) are the table of "The account's key in the tab": the default key and a bundle's key, each against no bundle, a bundle of the same key under another password, a bundle of another key, and bundles that carry no check value.
`apps/minds/scripts/generate_secrets_encryption_cases.py` writes the Python half of the encryption file and all of the rekey's, and the tests here recompute the TypeScript half from the inputs beside it.

The loop's cases cover the first write of a field and of an action, a refusal whose record another client renamed, recoloured, moved to another machine, destroyed, or gave another encrypted part, the third rebuilt write and the give-up after it, an encrypted part of a newer format or under another key, a record of a newer format, the bare record a lease writes, a client that holds no data key, and a retire.
The web answers how an exchange ended to whatever asked for the change, and the desktop's store keeps a change it could not write owed for its next sync, which the file's own description spells out.

The rewrite loop's cases are run for an account that has a master password, and each write that carries an encrypted part is checked to name the key it was sealed under, which the cases leave out of what they expect.

Both loops are one function (`rebuiltWrite.ts`, and `rebuilt_write.py` in the backend): a write is built on the copy the client holds, and built again, up to three times, on the copy the connector answers each refusal with.
The record's write, the settings document's and the entries an account keeps about what is shared with it (`connector/sharedWithMeEntries.ts`) all run through it.
The settings document's cases cover a refusal whose document another client changed in another setting, in the same one, in a field no client knows, or to hold the change already, an account's first document written by two clients at once, the third rebuilt write and the give-up after it, and a document of a newer format.

The account's settings document has two implementations that both stay: the desktop's backend keeps a replica of it, which it reads with no window open (`imbue/minds/desktop_client/settings/`, `account_settings_store.py`, `ui_api_settings.py` and `ui_api_held_settings.py`), and the web reads and writes the document at the connector.
`account-settings-cases.json` holds the cases both run, through `accountSettingsCases.test.ts` here and `account_settings_cases_test.py` there.

| Cases | What they hold both to |
|---|---|
| `reads` | What a stored document resolves to: each setting it does not hold at its default, and a document that holds one value its setting does not take read as holding nothing |
| `writes` | What a change writes: the fields it names, with every other field and every key this build does not know kept. A field sent as null is one left out, the window's hours come as a pair, a document at a newer format is never written, and a change after which the document would still hold a value its setting does not take is refused (`SETTINGS_UNREADABLE`) |
| `held` | What a workspace should hold of the account's update settings, when it is opened and when it is created, where a window of no length is left out |

The desktop's reading is the reference: a rule changes in both implementations and in that file together.
The file says which stored values it leaves out, where the desktop's reader converts a value of another type and the web does not.
The record's types (`AccountSettings` and `AccountSettingsWrite` in `models/accountSettings.ts`) are generated from the backend's models, so a field added there is one the front end has.

## How the web reaches the connector and a workspace

The web's page is served by the connector, so `web/transport.ts` sends every connector request to the page's own origin with the browser session's cookies.

| File | What it gives |
|---|---|
| `web/transport.ts` | `createWebConnectorFetcher(options)`: a fetcher for the connector that names the client, renews a lapsed session once and sends the request once more |
| `web/deploy.ts` | `createDeployCheck(fetcher)`: whether the connector has been deployed since the page was built, asked of `GET /version` |
| `web/channel.ts` | `readWebChannel()` and `writeWebChannel(channel)`: the release channel a web create names, kept in the cookie `minds_web_channel`, which Settings' "Channel for new workspaces" changes |
| `web/workspace/reach.ts` | `createWorkspaceReach(deps)`: where a workspace is, whether this browser is its owner there, and how a request reaches its shell |
| `web/workspace/routes.ts` | `createWebWorkspaceRoutes(reach, hooks)`: `workspace/routes.ts` over that reach, which says when a workspace turned out too new and hands on each answer a workspace gives of its backup state |
| `web/workspace/pictures.ts` | `createWorkspacePictures(deps)`: a workspace's apps, their icons and its wallpaper, read through the workspace's own routes |
| `web/workspace/addresses.ts` | `createWebAddresses(reach.addresses, routePrefix, reach.browser, accountId)`: a workspace's addresses, answered from its share address, except the tab address, which is the app's own page for the workspace (in a browser the check below finds unsupported, the workspace's own address, which is not framed) |

Every answer the web's connector fetcher hands back carries the mark a pass-through puts on what it forwards, since nothing stands between the page and the connector.
A failed connector call therefore reads `answeredBy: "upstream"` on both platforms, and `connector/failure.ts` needs no branch for the web.

A workspace is reached at its share address and never through the connector.
The only credential a request from the page carries is the share gateway's partitioned session cookie, which the browser stores only when the gateway's sign-in handoff ran inside a frame of the page.

- `reach.probe(id)` asks the connector for the workspace's share status and the gateway's `/_health` who this browser is there, and runs nothing.
  An ask of the gateway is given ten seconds, and one that ran out of them reads as a workspace that is not answering.
  The gateway names its services' labels itself, so a label is used only when it is one hostname label, the rule the connector holds its own to.
- `reach.ensureOwner(id)` does the same, and for a browser with no session there, or with another account's at a gateway whose `/_health` says whose it is (`user_id`), loads the shell's `/api/health`, naming the page's account, in a hidden frame, which runs the handoff, and asks again every second until the owner answers or 30 seconds have passed.
  A probe says whether it would (`isHandoffDue`).
  With `isHandoffHeldBack` it runs no handoff and answers what the gateway said: a create asks that way until the gateway answers at all.
- `reach.shellFetcher(id)` is what `createWorkspaceRoutes` sends through: it makes sure of the owner before the first request, sends only what the gateway admits from the page (`credentials: "include"`, `Content-Type`, and the methods the routes use), and on a 401 runs the handoff once more and sends the request once more.
  Each request is given a minute, which is what the desktop's backend gives one it passes on to a workspace, so a request that is accepted and never answered ends as a workspace that was not reached.
- `reach.browser` is the browser check. A handoff that had its time in a browser that has never been any workspace's owner, while the account is still signed in to the connector, means the browser does not keep such a cookie: every workspace is then one this browser cannot act on, and `onUnsupported` is called once.
  From then on no handoff is run and no request is sent to any of them but a poll's `/_health`, whose answer as the owner takes the verdict back.

## The web's lifecycle client

`web/lifecycle/client.ts` builds the three groups of `lifecycle/client.ts` from what it is handed (`WebLifecycleDeps` in `web/lifecycle/context.ts`): the connector's machine routes, the account's records and its data key, the account's settings, the browser's session, of which it asks who is signed in, the workspace's reach, and the workspace's routes, of which it asks the status alone.
The tab runs each operation itself (`runningOperation.ts`), so an operation goes on whether or not a page is subscribed, reports steps and no log lines, and ends with the tab.

| File | What it holds |
|---|---|
| `creation.ts` | The create form's options, and a create: the claim and the wait for the workspace |
| `duplicateName.ts` | The host name a name makes, and the check of a new name against the account's other workspaces and machines, before a create and a rename |
| `workspaces.ts` | Start, stop, restart (a stop, then a start once the connector says the machine has stopped) and destroy, and what is recorded about a workspace |
| `recovery.ts` | What is wrong with a workspace that does not answer, in the shape the recovery page reads, and the start or restart that fixes it |
| `machines.ts`, `createColor.ts`, `nearestRegion.ts`, `failures.ts` | The connector's machine routes the web alone calls (beside the connector client's `machines` group), the colour a create suggests, the regions the create form offers and the one it suggests, which is the nearest to the browser's timezone, and a failure in the shape the pages read, a refused resize among them |

**A create.**
The tab asks the connector for nothing before the claim: every request to it costs most of a second, and the connector holds the claim to what the tab would have checked.
The name is checked against the records and machines the page already holds (`heldLists`, which the adapter keeps as the feed and the pages last listed them, however old), and read from the connector only by a page that has listed none yet.
The update settings are the account's as read when the create form opened, and a create reads them itself only where that read failed or no form was opened.
The tab generates the workspace's SSH key and encrypts the record's encrypted part (what `SET_SSH_KEY` leaves on a record that had none) under the data key it holds (`heldSealingKey`), without reading the account's stored bundle first. What is sealed under a key that is no longer the account's would be lost, and the connector is what finds that: it refuses a claim that names another key than the account's.
It then sends one request, `POST /hosts/claim`, with the public key, the name, the region, the browser's release channel, the encrypted part and the check value of the key it was sealed under, the colour, and what the connector does not know of the workspace's initial data: the browser's timezone, the account's update settings, and where the backups go, which is Imbue Cloud.
A claim the connector refuses for that key (`key_not_current`) claimed nothing: the tab reads its key again at once. Where it then holds another default key, which a rotation of the connector's secret leaves it with, it claims once more under that key. Otherwise the create ends as failed.
A tab that hands out no key to seal under, as one that has read that the account's master password was removed elsewhere, sends no claim: the create ends as failed, and the web adapter loads the page again, which draws the gate.
The connector writes the workspace's whole record with the lease, hands the machine its initial data, and authorizes the key as its last step, so the workspace itself does not depend on the tab once the claim is sent.
The one thing the tab writes is the answer key: the claim answers the key the machine's doorway reported that it signs its answers with (`doorway_answer_key`), and the tab keeps it in the record's encrypted part (`SET_DOORWAY_ANSWER_KEY`), beside its wait for the workspace.
That is the only time the tab takes the connector's word for the key, and a write that fails does not fail the create.
A claim that names no key (its machine runs no doorway with a signed listener) and a tab that never sees the claim's answer (one loaded again while the claim runs) write none, and the record then names no answer key until a desktop writes it.
The tab then waits for the workspace to answer this browser as its owner and for its status to say the initial data was applied (`initialData.state`), and hands the page the address that opens it.
The claim answers where the workspace will be (`entry_label`, which the connector reads from the container's app registry), so the tab asks the workspace itself, at that address, every 300 milliseconds, and gives each ask five seconds: a relay refuses an address no tunnel has claimed at once, and no request to the connector stands before an ask. The first ask the workspace answers makes a connection through its relay, which takes seconds on a slow link, so the limit is one such a connection fits in.
It asks that way for as long as the reach uses the address unread (a minute). After that, and for a claim that answered no address, it asks the connector where the workspace is every three seconds, as a start or a restart does.

**The workspace loads while the create goes on.**
Until the workspace's gateway answers at the address the claim named, the tab only asks it whether it does, and runs no handoff.
When it answers, the create reports the step `opening-workspace`, and `creation.entryWhileCreating(id)` answers the address that opens the workspace from then until the create ends.
The creating page goes there at once: it raises the cover and loads the workspace's frame under it. The gateway sends a frame with no session through the connector's broker and back, so the frame is signed in on its way to the shell's page, and the workspace's first page loads beside what is left of the create.
The create itself goes on as it always has: it makes this browser the workspace's owner through the hidden frame, which is what finds a browser that keeps no session, and reads the workspace's status. So the browser is signed in twice over, once by each frame.
The cover lowers once the workspace has its first page on screen and the create has ended as done.
A create that ends any other way after the page went to the workspace takes the cover down and brings the page back to the creating page, when the user is still on that workspace. The tab keeps how such a create ended for the page that left, so the creating page says it at once, with no second wait for the workspace first. It is handed out once: the user trying the create again, or the creating page opened again later, waits for the workspace again.
A create whose claim answered no address reports no such step, and its page goes to the workspace when the create is done.

| How the wait ends | What the create ends as |
|---|---|
| `APPLIED` | Done |
| `FAILED` | Failed, with the workspace's own reason (`INITIAL_DATA_NOT_APPLIED`) |
| `NONE`, a state this build does not know, or a status with no such member | Failed: the workspace did not take its initial data (`INITIAL_DATA_NOT_APPLIED`) |
| A workspace too new for this build | Failed, with the sentence that says to reload (`WORKSPACE_TOO_NEW`), and no second try offered |
| No answer in three minutes, or an answer that this browser cannot act on the workspace | Failed: the workspace has not answered as its owner (`WORKSPACE_NOT_ANSWERING`) |

A claim that failed left nothing: the connector released the machine and deleted its record.
A create that failed after its claim answered left a workspace like any other, which the home page lists.
The creating page words each kind (`models/createFailureCopy.ts`) and, where no computer keeps a record of the attempt, offers "Try again" and the way back to the home page, and no Retry, Dismiss or Discard.
The sentence for a claim Imbue Cloud refused is worded from the capability list: it names the button the platform has (`retryLabel`), offers a run on this computer only with `hasComputer` and `hasLocalProviders`, and says to update the app or to reload the page by how the platform's client gets current (`routes.gettingCurrent`); the button that opens the app's updater is offered with `hasAppUpdates`.

**A create's id.**
A create is named by an id of the tab's own until the claim answers with the workspace's id, and the tab keeps which workspace each id came to name in `sessionStorage`.
The home page opens a create's page under its workspace's id, so the tab also keeps, until the page is loaded again, which of its creates each workspace's id names, and reads an id through that first: a create is found under either id, whether it runs or has ended.

| `resume(id)` finds | What it answers |
|---|---|
| A create this tab is running | That operation |
| A create of this tab's that ended with no page there to be handed its end: before a page asked for it, or not as done after its page had left for the workspace | That create as it ended, once |
| A create of this tab's that ended with no claim answered | That create as it ended. With `isTryAgain`, which only the creating page's "Try again" passes, a new claim with a new key under the same id: a page that is only loaded again claims nothing |
| An id the tab kept a workspace for | A new wait for that workspace |
| Anything else: a page loaded again while the claim ran, or a workspace another tab is creating | A create this tab cannot follow: a failed result that says nothing of how the create ended, and the creating page leaves for the home page |

The connector's list of machines says which machine a claim is still making (`is_claim_running`).
`creation.learnClaimed(machines)` matches such a machine to a claim of this tab's own by the host name it asked for, so the tab knows its own create's row before the claim has answered.
A match made while the tab asked for a name the connector then refuses it is taken back: the machine of that name is another create's.
A start, a stop, a restart, a resize and a destroy of such a machine are refused before anything is sent: the connector is still at work on it, and a stop or a release would fail its create.

**A new name.**
A name is refused, before a create and before a rename, when another active workspace of the account has it as its display name, or another of the account's machines has the host name it makes, in any case of letters.
A create checks against the lists the page holds, and the connector checks the claim against the account as it stands (`name_taken`, with nothing claimed), which is what catches a name taken since the page listed them, or in another tab.
A name the user typed then ends the create as failed (`NAME_TAKEN`). A name the tab chose itself is chosen again from lists read afresh and claimed once more, and a second refusal ends the create as failed.
The host name is the name's letters and digits in lower case, with every run of anything else as one dash, cut to 32 characters, and a name with no letter or digit is refused, before a create and before a rename, with the sentence the desktop's backend refuses it with.
A create with no name is named for the account's owner, as the desktop's backend names one: the first of "Gleb's Workspace", "Gleb's Workspace 2", ... that nothing has, with the host name it makes (`gleb-s-workspace`, `gleb-s-workspace-2`). The owner's name is the first word of the account's display name, else the first run of letters and digits of its email address with a capital. The create form asks for no name unless its advanced fields are opened.
The desktop's backend makes these names in Python (`host_names.py`), and the two make the same ones of every name: `host-name-cases.json` holds the cases, which `web/lifecycle/hostNameCases.test.ts` runs through `createNameOf` and `host_name_cases_test.py` through the backend's `resolve_create_workspace_name`.
A create that is tried again has its name checked afresh before it claims: where nothing answered the claim before it, that claim may have made its workspace after all, and the create then ends as failed (`NAME_TAKEN`) with a sentence that says to check the list.
A name of the tab's own that the connector refused made no workspace, so a create that ended with that name refused, or before another could be chosen in its place, has its name chosen again from those lists when it is tried again.
A rename and a recolour change the record's field: the record is the truth for a workspace's name and colour.

## The web adapter

`web/adapter.ts` assembles the adapter of a page the connector serves, and `web/*/client.ts` assembles each client from small files, as the desktop's does.
It has no computer client, one account (the browser session's), and the capabilities of the spec's section 4.4.
`hasMachinePermissions` is true: the Permissions tab, the request dialog, the titlebar's count of pending requests and the bell are drawn, over the web's machine client.
`hasServiceSignIn` is true: a workspace is signed in to a service in a sandbox the connector lends, and the shell draws the sign-in in a layer of its own (`views/shell/SignInLayer.ts`), which shows the sandbox's browser in a frame or, for a sign-in in the owner's own browser, a button that opens the login page in a new tab.
`hasBugReports` is the build's to say: true in a build the deploy step made, which names the Sentry project of its tier, and false in any other, which has nowhere to file a report (see "Bug reports").

**Which build carries it.**
`vite.web.config.ts` builds the same entry as the desktop's configuration, and resolves `current.ts` to `current.web.ts`, so the web build holds the web adapter and never the desktop's, and the other way round.
The page is served under a base (`routePrefix` on the adapter, `/web`), which the router's routes and every in-app link are under.

**Opening the account.**
`account.access` (`account/access.ts`) says what stands between the page and its account, and `index.ts` draws the gate (`views/shell/AccountGate.ts`) until nothing does.
A read that is not answered at once is waited for with the gate drawn as a spinner, so that a slow read does not leave the page blank.
The desktop answers that nothing ever does.
The web answers that the browser has no session (with where to sign in), that the account's email address is not verified (with where its emailed link is waited for), that a desktop the account was used from recently is older than the release the web needs (`DESKTOP_TOO_OLD`), that the account is from before the connector recorded its desktops and none has been seen on such a release (`DESKTOP_REQUIRED`), that the account is locked (it has a master password, and its key is not in the tab), that its master password was removed elsewhere (`MASTER_PASSWORD_REMOVED`: this browser has seen one for it, and the connector stores none), or that the connector could not be asked.
An account whose address is not verified is read no further: the read takes the browser to the connector's check-inbox page (`/check-inbox?next=<the page it left>`), which waits for the emailed link and comes back, and the gate links to the same page.
The connector judges the account's desktops (`GET /account/web-access`), and for either answer about them the gate offers one button, which reads again.
An account with no master password opens with no question: the tab reads its default key and holds it.
The gate's one form enters the master password of a locked account, through `account.masterPassword.unlock`, and offers to remember the key on this device.
For an account whose master password was removed elsewhere the gate says so and offers one button, which continues without one through `account.masterPassword.confirmRemoval`.
A key the tab holds is handed out only for the account it was unlocked for (`currentFor`), and a page whose session turns out to be another account's than the one it was opened for is loaded again, so nothing is ever sealed for one account under the key of another.
A page whose account loses its session while it is open is loaded again, and lands on the gate.
So is a page whose account turns out to be locked when its key is checked: a master password was set on another device, or set anew.
So is a page the gate had opened when the connector refuses one of its requests with a 409 that carries the code `desktop_update_required` (`web/transport.ts`): the connector holds every request of the browser's session to the answer about the account's desktops, and a desktop that has to update was seen since the page opened.
A page the gate has not opened is not loaded again for that refusal, since the gate is what it already shows.
A sign-out on the connector's accounts pages cannot reach the keys this page keeps in its own origin's storage, so it sends the browser to `<routePrefix>/signed-out` (`SIGNED_OUT_ROUTE` in `account/access.ts`): the read that finds no session there forgets the keys, as any such read does, and then leaves for the path of the connector's site that the address's `next` names, which is the page the sign-out would have ended on, or for the sign-in page when it names none or names anything else.
A page that is signed in at that address is sent by the router to the account's hub.

**An address that asks for none of the app.**
`landingNotice()` on the adapter answers the sentence the page shows in place of the app at such an address, and null at every other; `index.ts` asks it once as the page loads, before the gate, and draws the sentence alone (`views/shell/LandingNotice.ts`), so no account is read and the connector is asked nothing.
The desktop has no such address.
The web has one, `<routePrefix>/sign-in-callback` (`web/signin/callbackPage.ts`), where the redirect of a sign-in in the owner's own browser ends, in the tab the owner logged in with and with the provider's callback in the address's fragment.
The adapter acts on the visit as it answers: it leaves the callback in the origin's `localStorage` under the callback's `state`, takes the fragment out of the address, and tries to close the tab.
An address with no `state` in its fragment is told that there is no sign-in to finish, and a browser that keeps no storage for the origin that the sign-in cannot be finished there.
The connector names the same path (`WEB_BUILD_SIGN_IN_CALLBACK_PATH` in its `accounts_web.py`), and `sign-in-callback-cases.json` holds the two equal.

**The account client.**
Every group is a connector call from the tab.

| Group | On the web |
|---|---|
| `access`, `masterPassword` | The data key store (`web/account/dataKey.ts`): what stands in the way of the account, and its master password (see "An account's master password") |
| `sessions`, `webLogin` | The connector's own sign-out, its sign-in page, and its download page of the desktop app |
| `settingsDocument`, `heldSettings` | The account's document of kind `settings`, written as a change merged onto the document as stored; what a workspace should hold is built from it, with the browser's channel and the release feed the connector's `/version` names |
| `reportingChoice` | The account's answer on whether the web client reports its errors: a key of the same document, which the desktop does not declare and keeps as stored (see "Error reports") |
| `plan` | The shared read (see "An account's plan"), with the account's answer read from the connector (`GET /account`); an answer that names another account than the session's has the session read again |
| `profile` | The shared changes (see "An account's profile"), followed by a refresh of the feed |
| `aiKeys` | The account's records and the signed-in account, in the shape the mint page reads |
| `workspaceRecords` | Removing a record from the list: the connector's retire route, which refuses a workspace whose machine is still leased |
| `destroyedWorkspaces` | The list, composed from the connector's records, its repositories and its retention, and deleting a backup, whose delete is sent until the connector answers that nothing of it remains (`deleteWholeRepository`). A row offers no download: that needs restic on the user's computer |

**The workspace client.**
The web has no older path.
`web/workspace/routeOnly.ts` runs the shared method for a workspace that serves an operation's route, and answers a refusal for any other: `NEEDS_DESKTOP_UPDATE` for a template from before the route, the common `NEWER_WORKSPACE`, or that the workspace could not be reached.
The web's routes (`web/workspace/routes.ts`) raise the reload notice whenever a workspace turns out to be too new, whoever asked: an operation the user pressed, or the read of an update row.
The Updates tab's line for such a workspace ends on `routes.gettingCurrent`, so on the web it says to reload the page.
What the web leaves to the desktop app answers `MANAGED_FROM_DESKTOP`: giving and taking away web access, updating the backup software, and downloading a backup at a previous destination.
Visiting agents go through `reach.gatewayFetcher`, to the origin the gateway's `/_health` names as `auth_label`.
The suggestion switches are read and written through the workspace's own routes, as on every platform.

**A workspace's backups.**
`web/workspace/backupService.ts` is the shared methods: `changeBackupStorage` (Imbue Cloud's storage, or storage of the user's own, whose typed variables go to the workspace and never to the connector), `turnBackupsOff`, `writeBackupVerification`, `startBackupRun` and `writeBackupSettings`, each followed by a new read of the workspace.
`web/workspace/backupBrowser.ts` lists a workspace's backups and downloads one through the workspace's own routes, and asks `reach.ensureOwner` for the shell's address the download's frame loads.
It adds `is_master_password_needed_for_own_storage` to the list: true for a workspace whose record is an Imbue Cloud record unless the tab holds the key of a master password.
An account with no master password seals that record's encrypted part under a key the connector can derive, and a tab that holds no key for the account is answered as one of those.
The Backup page's storage form offers storage of the user's own only once that reads false, on every platform; the desktop's backend answers the same member on its own listing.
The tracker is handed `supplyStorage` (`oneSupplyAtATime` over `supplyBackupStorage`, as the signed-in account), so a workspace read as awaiting Imbue Cloud storage is supplied without anyone asking.

**The mirror of a workspace's backup credentials.**
A workspace makes its repository's password itself, so its credentials flow from the workspace to the record and never back.
The web's routes hand `web/account/backupMirror.ts` each answer a workspace gives of its backup state, whoever asked for it.
The mirror takes the digest of the record's `restic_env` and hands both digests to the shared `backupCredentialsToMirror`, then applies the action it answers through `applyChange`: `SET_BACKUP_CREDENTIALS` with the text read from the workspace, or `ARCHIVE_BACKUP_CREDENTIALS` when the workspace uses none.
It keeps the digest it took of a record at each revision, so an answer that finds neither side moved decrypts nothing.
It writes nothing to a bare record, to a record the tab cannot open, or for a workspace that did not answer: a reading the tracker kept is never mirrored.
Nor does it read or write anything for a record the sealing rule excludes, which is one of a workspace that is not on Imbue Cloud while the account has no master password: those credentials stay on the desktop that runs the workspace.

**A workspace's apps and pictures.**
A workspace refuses an image a page of another site asks for, so `web/workspace/pictures.ts` reads them with the workspace's session through two routes: `GET /api/workspace/apps` and `GET /api/workspace/wallpaper`.
An app's row keeps the apps that are not the system's own, and an icon is drawn from a `data:` address that holds its markup, once the markup has passed the rule the desktop's backend serves icons by and the browser's own parser (DOMPurify).
The store also keeps the markup of every app's icon that passes the backend's rule, the system's own apps among them (`iconsOf`), and the web's reads of a workspace's sharing answer it as `service_icons`, which the Sharing page cleans as it draws an app.
The wallpaper is drawn from a `blob:` address made of the bytes, which the connector's content security policy admits as an image source.
The address holds the image until it is given up, which happens when the workspace answers another wallpaper or none, and when the workspace is destroyed.
It is taken when it is a PNG, JPEG or WebP image of at most 8 MiB, which is what the desktop's cache takes (`wallpaper_cache.py`).
Each is named a version from a digest of what was read, as the desktop's rows are.
The feed reads both when it first finds a workspace running, and `images.refreshWallpaper` reads them again each time the workspace is opened.
A read of a workspace's sharing asks for the apps alone when they have never answered, which does not count as a read of its pictures: the feed still reads its wallpaper.

**The feed.**
`web/feed/feed.ts` reads and `web/feed/rows.ts` derives, and the stores are handed the same frames the desktop's socket delivers.

| Frame | Read |
|---|---|
| accounts, providers | At start, from the account the page was opened for, and whenever a poll finds it changed |
| workspaces, health | Every 15 seconds while the page is visible, and at once after a lifecycle operation, a change to a record, or an action on a shared workspace |
| update facts | Every 5 minutes while the page is visible, when the set of workspaces this browser is the owner at changes, and after every update action |
| apps and pictures | When the feed first finds a workspace running, and each time it is opened |
| workspace stopped | When the tab's own stop of a workspace ends, and not when a restart stops it on the way |
| requests, notifications | On the poll of the workspaces, from each workspace whose share gateway names a machine origin; at once when a page asks for a request the stores do not hold; and whenever a page's own read of a machine's requests, or its verdict on one, changes what is held |

`rows.ts` holds the table of what each thing the web can find of a workspace is shown as, read in this order.

| What the web finds | What the row shows |
|---|---|
| A workspace this tab is creating | A create under way, which the tab's creating page follows |
| A machine whose claim the connector says is running, which is not this tab's | Being created, under its record's name and colour: a card that opens nothing and offers nothing |
| A machine whose record is bare, as a lease writes it | No row: it is a desktop's create |
| A record, a running machine, and `/_health` answering the owner | Running |
| A record, a running machine, and no answer | Not answering |
| A record and a machine that is stopping, stopped or starting | That state |
| A record of a workspace with no web access | Managed from the desktop app |
| A record of a workspace a desktop runs itself, before it has been asked | Being checked |
| A destroyed record, or an Imbue Cloud record with no machine | No row |
| A record, no machine, and `/_health` answering the owner | Running, with nothing offered on its machine |
| A record, no machine, and no answer | Not answering, with nothing offered on its machine |
| A workspace someone else shared with the account | Shared |

A machine whose claim is running is not asked at its share address, whatever else is true of it.
A record that is not bare is a workspace like any other once its claim has ended, whoever created it: nothing is left for the window that lists it to finish.
A running machine with no answer that this tab is starting or restarting (`lifecycle.bringingUp`) is being brought back and not unwell: its health reads as recovering, with which of the two it is, and the workspaces are read again when the operation ends.
A workspace a desktop runs itself has no machine here, and the desktop app alone starts, stops, restarts, resizes and removes it: the row the web opens offers no restart (`supports_restart`, a member `platform/feed/messages.ts` adds to the row the backend's model describes), and one on a computer says which (`remote_kind` is `other_device`, and `location` names the computer).
A workspace a desktop runs itself that does not answer reads as not answering too, and its recovery state says which computer it runs on, since the web has no machine of it to start.
One whose record names a connection to a cloud account of the user's own (`ownCloudLabelOf`) is on no computer: its row with no web access reads "on your AWS account", its recovery state says it runs there and is started from the desktop app, and the row the web opens names no computer.
A workspace a desktop runs itself is drawn once before it has been asked, as a row that reads "Checking…", says nothing of where it runs, and cannot be entered.
The first poll gives the stores the account's rows before it probes any workspace, so that a list that is being read is never drawn as an account with no workspaces; a store that nothing has answered yet says so (`WorkspacesStore.isLoaded`), and the home page draws that as loading.
A poll probes each workspace (`reach.probe`) and runs no sign-in handoff; the feed runs one (`reach.ensureOwner`) for a workspace whose probe says a handoff is due, once in five minutes.
The update facts name the workspaces this browser is the owner at, and keep one whose update is under way while it does not answer: the tracker drops what it holds of a workspace the facts no longer name, and an update takes a workspace's services down.
`isConnected` is whether the connector answered the last poll.

**Pending requests.**
`web/feed/requests.ts` reads each machine's `requests` and derives the two frames from what the tab then holds (`web/machine/requests.ts`): the count, the ids and each id's workspace for the requests store, and one notification for each pending request, and nothing else, for the notifications store.
A machine whose doorway does not name `requests` is not asked.
A poll gives the machines ten seconds; one that takes longer is read as unanswered by that poll, and what it goes on to answer reaches the stores when it lands.
A machine that goes unread keeps what it last answered for one poll, and then holds none.
A notification is titled as the request's row in the Permissions tab is, from the machine's catalog, which is asked for until it has answered once for a request that needs it.

The requests store reads ahead what the dialog of each request it is told to warm is drawn from (`applyRequestsMessage(message, warmIds)`), which is every pending request unless its feed names fewer.
On the web a read ahead is a signed round trip to the request's machine, so the feed names the requests of the workspace the page shows (`setClientState`), and feeds the store again when that changes.

`feed.readPendingRequestsNow(workspaceId)` reads one workspace's requests at once.
The workspace frame calls it when a chat's card asks for a request the stores do not hold, before it opens the review.
The desktop's feed has no such method: its socket delivers each request as it is filed.

**The tab's own notices.**
`notices.current()` answers the reload offer (the connector was deployed since the page was built, or a workspace is newer than this build knows) and the unsupported-browser sentence.
The shell draws the first of them in its strip over a workspace and in a hub page's notice, whenever the app has no condition of its own to say there.

## A workspace's sharing

Who a workspace is shared with has two owners.
The workspace holds its grants and whether it has share materials, and serves both through its routes.
The connector holds the share that gives the workspace its address on the web, the invitations it makes from its own copy of the grants, and every account's identity.

`workspace/sharingOperations.ts` composes the two, and is the same code on every platform: `read`, `readLocal` and `saveGrants` take a `SharingSubject` (the workspace, the host its share is known by, the account it is shared from, and what the caller knows that neither owner says) and answer the document the share panel draws from.
A save checks the new entries (`workspace/shareGrantRules.ts`), resolves each granted account through the connector, writes the workspace, and then tells the connector when the workspace has an address on the web.
A save is a whole document, and the grants have other writers: the owner's other clients, and the workspace's share gateway, which turns an invited address into the account that arrived with it.
So a save also takes the grants its document was built on, which the share panel keeps from the document it last drew its rows from.
`saveGrants` writes nothing when the workspace no longer holds those grants, and names the workspace's `grants_revision` in its write, so the workspace refuses it when they change between the read and the write (a template from before the revision is sent none).
Either way it answers the reason `GRANTS_MOVED`. The panel then reads the grants again into its rows, which keeps the rows still saving and the removals still pending, and sends its change again on top of them, up to three times before the row offers its retry.
The connector refuses an entry only after the workspace has stored the document that named it, so that refusal carries the stored document (`grants`), and the panel builds the save that takes the entry back out on it.
A failure is a sharing failure (`workspace/sharingFailures.ts`): a sentence, and the `reason` the panel words its own sentence from.
The refusal of a workspace this build is too old for is the one every workspace method gives (`workspace/refusals.ts`), with the reason `NEWER_WORKSPACE` added.

An invitation, its outcome, the mobile access link and an account's record are methods of the connector client (`connector/shareInvitations.ts`, `connector/users.ts`), called as the account the workspace is shared from.

Three things are behind `hasPublishing`, which a platform with the user's computer has: giving a workspace an address on the web, taking it away, and following the address as it comes up.
The Sharing page and the titlebar's Share are on every platform; without the capability the page says where sharing is turned on and offers the rest.

Visiting agents are listed, invited, revoked and given or taken apps, and the invites not used yet are listed and cancelled, through the share gateway's own routes, which answer at the workspace's share address alone.
The list of agents names the operations the workspace's template has beyond the first three (`operations`: `grants.apps.write`, `invites.read`, `invites.cancel`), and the share panel offers a control only for one the workspace names, so a workspace on an older template is asked for nothing it lacks.
What the gateway answers is read as another template version's: a member this build does not know is ignored, one that is missing reads as its empty value, and a list of invites that cannot be read is a failure, never an empty list.
`createGatewayVisitingAgents` in `workspace/visitingAgents.ts` is that method, over a fetcher a platform that reaches the share address supplies.
The desktop's local forward does not reach the gateway, so the desktop runs the workspace's own program through the backend.

On the desktop, `desktop/workspace/sharing.ts` chooses between these methods and the backend's handlers with `routeOrOlderPath` (see "What a client asks of a workspace").

A client also keeps each workspace's share link across launches (`savedLink`, `saveLink`), so the share panel can draw the link and its code at once while its first read of the share is still out.
The panel writes it from every document Imbue Cloud answered: a published share's address and its targets' labels replace the kept copy, and a share that is off clears it; a document only the workspace answered, or one that could not tell, changes nothing.
It holds nothing about who the share admits, and a copy that cannot be read or written costs only the wait it saves, so neither is shown, only logged to the console.
The desktop keeps it in a file of the backend's (`GET` and `PUT /api/v1/workspace-sharing/<workspace>/saved-link`), because the page's own storage is lost with the port each launch takes; the web keeps it in the browser's `localStorage`.

## What is shared with an account, and the shares it holds

Both are groups of the connector client, written once against the connector's own routes.

**Shared with me** (`connector/sharedWithMe.ts`) is the listing of the workspaces others shared with the account, the account's responses to it (accept, decline, report), and the account's own entries: the verdict of each share's last open, and the links the user pasted by hand.

- The listing is `GET /shares/shared-with-me`, read again only when the connector's match set (`.../matches`) moved or the listing held is ten minutes old (`sharedWithMeListing.ts`).
- An entry is one document of the account's, of kind `shared_with_me`, whose id is the share's key or the first forty hex characters of a pasted link's SHA-256 (`sharedWithMeEntries.ts`).
  Its metadata is the entry in plain text (`kind`, `link`, `last_verdict`, `last_verdict_at`, `label`), and it has no encrypted part, so reading and writing one needs no data key and goes through the connector client alone.
  A write is built on the document as stored and built again on the document the connector answers when it refuses one because the document moved; a document a newer client wrote (`document_format` above 1) is read and never written.
  Removing a pasted link marks its document deleted, and pasting the link again writes over that document.
- `sharedWithMeRows.ts` joins the two into rows, in the shape the desktop's backend sends its own rows in.
- What is held is checked against the connector before an action when it has gone a minute unchecked, and read again when it does not name the key an action is for.

| What differs | The web | The desktop |
|---|---|---|
| The home page's rows | The feed asks `rows()` on every poll | The backend's workspaces frame, from its own copy of the listing and the entries |
| Signing a share's frame in (`redeemUrlFor`, `confirmAccountFor`) | The browser holds the account's session, so the share's own sign-in runs in the frame, which is shown as it loads (`is_confirmed_in_frame`). The frame's address names the page's account, so a share gateway that reads it has that sign-in ask the frame's visitor nothing; for an older gateway the page first tells the connector that its account is the one the share opens as (`POST /share/confirm`), to the same end | `POST /ui/api/shared-with-me/handoff`, which mints a single-use code; the frame loads the address it answers first |
| Checking a pasted link's address (`isShareOrigin`) | The page asks the address's `/_health`, which the share's gateway admits from a page the connector serves | `POST /ui/api/shared-with-me/link-check`: the gateway does not admit the app's own page |
| After a change (`onChanged`) | The feed reads the workspaces again | `POST /ui/api/shared-with-me/refresh`: the backend reads the listing and the entries again, for its frame's rows and for the gate that refuses every owner action on a workspace that is only shared with an account |

An action that changes a row the page is looking at (a decline, a report, a removal, a pasted link, a refresh) waits for `onChanged`; an open, a retry and a verdict do not.
A backend that could not be told reads both again at its next sync pass, within a minute.

**The shares an account holds** (`connector/shares.ts`) are the connector's list of them (`GET /shares`), each joined to the account's record of its workspace (`GET /sync/records`), so a share whose workspace is destroyed or unknown reads as leaked.
Removing one is its removal at the connector.
A workspace keeps what it holds of a share until something that reaches its machine clears it, so the desktop hands in two things (`desktop/connector/shares.ts`): which of the account's workspaces this computer runs (`GET /api/v1/account-shares/<account>/hosted`), which a row names as "This device", and `stopSharing`, the backend's unpublish (`DELETE /api/v1/account-shares/<account>/<host>`).
A removal on the desktop asks the backend first, and removes the share at the connector itself only when the backend answers that this computer runs no such workspace (`404`, reason `NOT_HOSTED_HERE`).
The page offers the removal of a share whose workspace is still in use only with `hasPublishing`.

## Error reports

`errorReports/` reports a failure the page's own code did not handle, on every platform: an exception that nothing caught, and a promise rejection that nothing handled.
The design, and what a report holds, is `specs/web-desktop-consolidation/phase_5_web_error_reporting.md`.

| File | What it holds |
|---|---|
| `capture.ts`, `captureAtStart.ts` | The window's two listeners. `index.ts` imports `captureAtStart.ts` before anything else, so a failure of any other module is caught, and waits until the reporting is started |
| `thrown.ts` | What a report says of a thrown value: its type, its text and its stack, and never what a value that is no error holds |
| `reporter.ts` | What becomes of a failure: the bounds, the two asks of the platform, and what is held while the platform cannot say or nobody has answered |
| `platform.ts` | `PlatformErrorReports`, the adapter's `errorReports` member: what a platform answers about a report |
| `sender.ts` | The SDK's client, the gate before its transport, and the trial that says whether a report would be made of a failure at all |
| `event.ts` | The event built from a failure, and the parts of it that may leave the page |
| `frames.ts`, `frames.worker.ts`, `frameResolver.ts` | A report's frames resolved from the source map of the page's own script, in a worker |
| `start.ts` | The above put together for the running page, and the probe |

**What a platform answers.**
The reporter asks the platform about each failure when it is caught, and once more as the last thing before its report leaves.

| `ask()` answers | When |
|---|---|
| `SEND`, with a destination | The choice that governs the page is yes, as far as the platform can know it now |
| `DROP` | The choice is no, nobody is there to make it, or the page has nowhere to report to |
| `UNKNOWN` | The platform could not find out. The reporter holds the failure and asks again |
| `UNANSWERED`, with the project a report would be for | Whoever makes the choice has never made it. The reporter holds a failure a report would be made of, ten at most and the earliest, and waits on the answer's `whenAnswered()`, which has them asked. Only the web answers this |

| | The web | The desktop |
|---|---|---|
| Whose choice | The signed-in account's, a key of its settings document (`web/errorReports/reports.ts`) | The install's, which the backend keeps (`desktop/errorReports.ts`) |
| How `ask()` learns it | From what the browser keeps for a minute of the stored answer (`web/errorReports/choiceRecord.ts`), and from a read of the document otherwise | One request to the backend for each ask, `GET /ui/api/error-reporting` |
| The destination | The Sentry project the deploy step built in for its tier (`web/errorReports/destination.ts`). A build made any other way names none, and reports nothing | What the backend answers with the setting |
| The id a report carries | One the browser makes and keeps (`web/errorReports/browserId.ts`) | The install's `anonymous_user_id` |

**What the browser keeps of the account's answer.**
`web/errorReports/choiceRecord.ts` keeps two things in the browser's storage, which every tab reads when it is asked about a report.
The record is what the connector stores, as the browser last learned it: every read and write of the settings document tells it (`onReportingChoiceLearned`), as of when the read was begun or the write answered, and what was learned as of later stands.
The refusal is a no that was asked for in this browser: it holds from the moment it is asked for, whatever is read meanwhile, until the connector has stored it.
One the connector never answered, because the page was closed first, is stored when the adapter next learns who is signed in (`settleOwedRefusal`).

**The question of an account that never answered.**
`web/errorReports/question.ts` holds, in the tab's memory, which account the tab is asking and what waits on its answer.
An account is asked when a failure of the page waits on it and not before, so a page that opens asks nothing.
The wait ends when the tab learns an answer that was given, from its own read or write of the settings document or from what another tab kept, and when the browser is no longer signed in to the account.
`account.reportingChoice.onAsked` tells a page which account is being asked.

**The rules a change keeps.**

- A report holds the parts `sendableEvent` in `event.ts` copies, and no other.
  The gate in `sender.ts` cuts every event to them as the last thing before the network, and lets nothing else the SDK hands its transport through.
  A part is added there, in section 7.5 of the spec and in the documents that tell users what a report holds, together; `sender.test.ts` reads the request the real SDK makes and fails on a part that is not listed.
- Nothing watches the page.
  The client is given no integration that records clicks, requests, navigation or console output, and `Sentry.init` is never called, so the page sends Sentry nothing while nothing has failed.
- A platform's `ask()` answers from the choice as it stands when asked, and never from something decided when the page was loaded.
- Nobody is asked for a failure no report would be made of.
  Whether one would be is the word of the SDK's own filters (`wouldReport` in `sender.ts`), asked before `whenAnswered()` is called.
- Nothing here may throw into the page, or make the page wait: reporting that fails loses the report and changes nothing else.

**The page's side of the choice.**
`models/reportingChoice.ts` holds the account's answer for a page, on a platform with `hasAccountReportingChoice`.
The shell draws the question while the platform has the account asked (`views/components/ReportingQuestionModal.ts`), and reads no stored answer for the question's sake.
Settings' Account tab shows the answer and changes it (`views/pages/settings/ErrorReportingSection.ts`).
A platform without the capability draws neither: its choice is one of the app's own settings.

## Bug reports

`bugReports/platform.ts` is `platform.bugReports` on every platform: `file(report)` files a bug report a person wrote, and answers the id the report is found by (`event_id`).
The help form's model (`models/help.ts`) is its one caller.
What a report holds on the web, and why, is `specs/web-desktop-consolidation/phase_5_web_error_reporting.md`, section 13.

| | The desktop | The web |
|---|---|---|
| Who sends the report | The local backend (`POST /help/report`), which collects from the user's computer and from the workspace the report names | The page itself, straight to Sentry (`web/bugReports/`) |
| Where it goes | The Sentry project of the backend's tier (`minds-<env>`), with its files in S3 | The Sentry project a report of the page's own failure goes to (`minds-frontend-<env>`), with its texts attached to the event |
| The account's answer on automatic reports | Not asked about: a report is sent because someone asked for it to be | The same |
| Help from an agent in the workspace, and the workspace's logs and recent chats | Offered: the computer starts the agent (`computer.help.assist`) and collects the rest | Not offered (`hasComputer`): no workspace route does either yet |

A platform with no computer starts no agent and collects nothing from a workspace, so the form there is the report alone: the description, what an error attached, and whether Imbue may ask for remote access.
The model answers that from `hasComputer` (`isAgentHelpOffered`, `isDiagnosticsCollected`), and the shell offers no assist in the route it opens the form with.

**The web's report.**

| File | What it holds |
|---|---|
| `web/bugReports/reports.ts` | The group: where a report goes, who is signed in, the workspace it names, and what the form is answered |
| `web/bugReports/event.ts` | The event built from a report, the two files it attaches, and the parts of an event that may leave the page for one |
| `web/bugReports/sender.ts` | The SDK's client, the gate before its transport, and how the send ended |

- The destination is the build's (`web/errorReports/destination.ts`), under the id the browser's reports of failures carry (`web/errorReports/browserId.ts`), so that a bug report and the failures of the same browser are found together.
  A browser that keeps no id has one made for the report.
- The event is found the way a desktop's is: the tag `manually_submitted`, a title that begins `[bug report]`, a fingerprint of its own, and one document under `extra.bug_report` whose members are named as the backend names them (`report_collector.py`).
  The document names the signed-in account's address (`app_diagnostics.signed_in_account_emails`) and, for a report about a workspace, what the account's record says of it.
- The event's message is `[bug report]` and what the person wrote, every line of it, or what the error held for a report sent on that alone (`bugReportMessage`).
  Sentry draws the issue's title from the message's first line, shows the rest with the event, and scrubs none of it.
  It keeps 8,192 characters of a message and cuts the rest without a word, so a longer text is cut here, with a line that names its file.
- Sentry's scrubber replaces a whole text of that document with `[Filtered]` when it finds a word such as "auth" or "token" anywhere in it.
  So what the person wrote and what the error held also travel as two attached files, `description.txt` and `error-details.txt`, which are the copies to rely on.
- Nothing is read from the connector for a report: the account is the session as last read, and the workspace's record is the one last listed.
  A report is filed when something is wrong, which may be the connector.
- The form is told how the send ended: the report's id, a request that failed (with a sentence that names a content blocker, which stops a request to Sentry as a lost connection does), a send that got no answer in thirty seconds (the report may still arrive), or the status Sentry refused it with.
- The form's address carries a report of its own (`description`, `agent_report`, `workspace_name`) only where the user's computer writes one there (`hasComputer`).
  On the web the page takes the workspace from the address and nothing else, since anyone can write a link.

**The rules a change keeps.**

- A bug report holds the parts `sendableBugReport` in `web/bugReports/event.ts` copies, and no other, beside the two files `BUG_REPORT_ATTACHMENT_NAMES` lists.
  The gate in `web/bugReports/sender.ts` cuts every event to them as the last thing before the network, as the gate of a failure's report does, and `sender.test.ts` reads the request the real SDK makes and fails on a part that is not listed.
- A part is added there, in section 13 of the spec and in the documents that tell users what a report holds, together.
- A text of a report is cut by `inlineCopy` in `web/bugReports/event.ts` and nowhere else, which leaves no half of a character.
  Sentry drops an event whose text ends in the first of the two code units an emoji is written as, and still answers the request as a success, so the form would show the id of a report that was never stored.
- What the person wrote, and what they were shown before they sent it, leave as written: no address in them is cut.
  What the page itself adds (a tag, the user agent) is cut as it is for a failure's report.
- The SDK is told how deep the document goes (`normalizeDepth`): left to itself it replaces everything below a depth of its own with a placeholder, the account's address among it.
- Each report goes out on a transport of its own.
  The SDK's transport remembers what Sentry said of earlier requests and holds back parts of a later envelope on the strength of it, so a report after a refusal would leave as its files with no event, and be answered as sent.

## Tests

A test hands a model the desktop adapter over its own fake, so the fake sees the path and init the running app would send.

| The test's fake is | The model is handed |
|---|---|
| A function answering `RequestResult` | `platformOverJson(fake)` |
| A function answering `Response` | `platformOverFetch(fake)` |
| A `LifecycleDeps` fake | A `platform = platformOverLifecycleDeps(this)` member on the fake |

The helpers are in `src/testing.ts`, with eight more that change what one of those adapters is.

| Helper | What it gives |
|---|---|
| `withoutComputer(platform, capabilities?)` | `platform` with no computer client and every capability a platform may lack false, apart from the ones `capabilities` gives back |
| `withCapabilities(platform, capabilities)` | `platform` with those capabilities replaced and everything else as it was |
| `withBackupReadings(platform, readings)` | `platform` with what was last read of each workspace's backups replaced, for a page drawn from a reading no workspace was asked for |
| `withMachineSize(platform, machineSize)` | `platform` with its read of a machine's size replaced, for what a model does with the size and with the resize offer that follows it |
| `withMachineCredentials(platform, credentials)` | `platform` with some of what its machine's credentials do replaced and everything else as it was, for what a page does with a sign-in, whichever platform runs one |
| `withReportingChoice(platform, choice)` | `platform` as one where whether the client reports its errors is the signed-in account's own choice, which `choice` answers (`account/reportingChoice.testing.ts` holds one a test controls) |
| `withBugReports(platform, bugReports)` | `platform` as one that files a bug report through `bugReports`, for what a page does with a report, whichever platform files one |
| `platformWithForwardOrigin(origin)` | The desktop's adapter of a page served with that origin as the local forward's |

`signInSessionOf(overrides)`, beside them, is a browser sign-in as a platform that shows one hands it out (`machine/signInSession.ts`): a browser made ready before anyone asked for a sign-in, with `overrides` in place of what that says.

Every workspace of `platformOverJson`, and of a lifecycle fake, is on a template from before the workspace routes, so an operation that has an older path reaches the backend's handler, and the fake with it.
Every machine of `platformOverJson` runs no doorway, so each operation of the machine client reaches the backend's route, and the fake with it.
A test of the path through a doorway hands the client `platformOverFetch` and answers the status route (`isMachineStatusRequest`) with `doorwayStatusResponse(operations)`, or with `noDoorwayResponse()` for a machine that runs none; `desktop/machine/client.test.ts` is the pattern.
`machine/fixtures.testing.ts` holds a snapshot, a catalog and a pending request as a machine answers them, a pending request as a page reads one, what a machine holds of the update of its own software and a run of one, and builds a catalog's permission.
`machine/doorwaySource.testing.ts` reads the words of a type, a constant, a list and a record out of the doorway's sources, for a test that holds a list or a value here to it.
`models/inbox.testing.ts` is a backend for the request popup's suites, and its `isKeptOnMachine` makes the machine one that keeps its own requests (`models/inbox.keptOnMachine.test.ts` is the pattern).
`platformOverLifecycleDeps(fake, workspaceRoutesFetch(operations, answer))` gives a lifecycle fake a workspace that serves `operations`, whose routes `answer` answers.
Any other test of the path through a workspace's routes hands the model `platformOverFetch`, and answers the status route with the operations the workspace serves.
A test that replaces the global `fetch` answers the status route too: `isWorkspaceStatusRequest` and `olderTemplateStatusResponse` in `src/testing.ts` are a workspace on an older template.
`workspace/backups.testing.ts` holds a workspace that serves the backup routes and the connector's repositories, for a test of a shared backup method.
`connector/sharedWithMe.testing.ts` and `connector/shares.testing.ts` hold the connector and the backend as a desktop window reaches them about what is shared with an account and about the shares it holds, for a test of a page or a model that acts on either: a test's `fetch` hands them each request, and reads what was sent from them.
`workspace/updateState.testing.ts` builds a workspace's account of its updates as its update routes answer it, and what a desktop's backend hands over of a workspace on an older template, for a test's fake of either.

`withoutComputer` is no platform anyone runs.
It is what shows that a page asks for a capability before it offers what the capability hides: a page's `*.capabilities.test.ts` draws it there and looks for what must be absent, then gives one capability back and looks for what it brings.
A page reads `getPlatform()`, so such a test replaces `platform/current` with `vi.mock`, falling back to the real module for the singletons made as modules are imported (`views/pages/LandingPage.capabilities.test.ts` is the pattern).

A fake that answers results sees a connector call, with the pass-through's path, and answers it with a result.
It never sees a request to a workspace's own service: a model that sends one is handed `platformOverFetch`.
A test that replaces the global `fetch` hands the model no adapter: the running app's transport reads the global when a request is sent.
A test that asserts on the URL of a request writes the path out, since no model builds one.

An operation waits between its checks on the scheduler its caller hands it (`OperationOptions.schedule`), so a test decides when a wait ends.

| The model's waits are driven by | The operation's are driven by |
|---|---|
| A `LifecycleDeps` fake's `schedule` | The same fake: the model hands its `deps.schedule` on |
| vitest's fake timers | The same timers: with no scheduler, the desktop's operations call `setTimeout` when a wait starts |

The desktop adapter's own tests use `desktop/recordingBackend.testing.ts`, a backend that records each request, stream and wait.
The web adapter's own tests use `web/fakeConnector.testing.ts` (a connector that keeps the real one's rules for machines, records, documents, the default key and a rotation of the secret it is derived from, the key bundle, a rekey, the key a write names and backup repositories, and a clock the test moves), `web/workspace/fakeGateway.testing.ts` (a workspace's share gateway), `web/workspace/fakeShell.testing.ts` (the workspace routes behind it) and `web/lifecycle/fakes.testing.ts` (tabs opened on one account).
`web/world.testing.ts` assembles the whole adapter over them, one for each browser a test opens, with stores bound to that adapter.
`web/machine/fakeMachine.testing.ts` is a stand-in for the machine origin: a signed listener that verifies a request by the profile's steps, opens the envelope, carries the operation out against the state a test gives it, and answers a sealed and signed answer.
A test tells it to refuse, to sign with another key, to change either of its keys, to be closed, and to run on a clock of its own.
Its doorway names every operation this front end sends, the read of the update of its own software among them, which it answers from its `update` member as that stands.
`world.createWorkspaceWithMachine(browser)` creates a workspace whose machine is one, behind the fake gateway's machine origin; `web/machine/client.test.ts` drives the sender through one with no world around it.
`web/signing/machineEnvelope.testing.ts` is the machine's side of the envelope alone.
`web/errorReports/browserStorage.testing.ts` is a browser's storage as its tabs share it, which a world's browser holds as `reportingStorage`: `world.openBrowser(browser)` opens another tab of the same browser.
`web/bugReports/sentry.testing.ts` is a stand-in for Sentry's ingest host, which reads each envelope it is handed into its header, its event and its attached files; a world holds one as `sentry`, where the bug reports its browsers file arrive.
`errorReports/frames.testing.ts` is a script and its source map made by hand, so that a test knows what every position of it maps to.

## The lint rule

No file outside this directory may call `fetch`, open an `EventSource` or a `WebSocket`, or begin a string with a prefix of the backend's routes.
`backend-route-prefixes.json` holds the prefixes, and a backend test (`imbue/minds/test_frontend_route_prefix_alignment.py`) fails when the backend registers a route under a prefix the file lacks.
No file outside this directory may import from `desktop/` or from `web/` either: what a model or a view needs of a platform it takes from the adapter.
Nor may one import `requireComputer` or read an adapter's `computer` member: it takes the client with `askComputer` or `computerFor`.
Inside this directory, a file both builds carry imports from neither `desktop/` nor `web/`, and neither of those imports from the other, so that neither build carries the other's implementation: only `current.ts` and `current.web.ts` name one.
The tests (`*.test.ts`, `*.testing.ts`) and `src/testing.ts` are exempt from all of them.
`src/lintRules.test.ts` runs the configuration over a line of code as a file at a given path, which is how a restriction is shown to refuse what it is there to refuse.

## Tracing

The adapter also carries the page's own trace: `startTracing(bootstrap)` starts it when the state the page was served with asks for one, and `span(name, fn)` runs `fn` as a named span of it.
A model that wants an operation in the trace calls `platform.span`, which just calls `fn` on a platform, or a page load, that keeps no trace.
