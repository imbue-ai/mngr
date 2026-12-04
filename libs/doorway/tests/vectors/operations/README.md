# Operation vectors

Each `*.json` file here holds cases for the owner's operations of one group: what a machine holds, what a client sends, what is answered, and what the machine holds afterwards.
They hold three implementations together: the doorway (`tests/operationVectors.test.ts` runs each case against the doorway's operations over a temporary directory), the handlers the desktop's backend answers the same operations with for a machine that runs no doorway (a test in `apps/minds` runs each case against a handler over the desktop's copy of a machine), and the front end, which reads each answer with its own types.

The backend's side of a case runs over stand-ins: a fake machine in place of a remote one, a stand-in for latchkey, and a fake client of the desktop's gateway.
So a case holds the backend's handlers to an answer, and not the latchkey a desktop runs for real.

The design is `specs/web-desktop-consolidation/phase_8_owner_operations.md`, and the shapes are `src/operations/types.ts`.
The cases of `update.json` are of the owner's read of the update of a machine's own doorway, whose design is `specs/web-desktop-consolidation/phase_10_machine_update.md`.
An update is started on the agent side, which is no owner operation and has no case here: the doorway's own tests hold it.

A file is `{ "cases": [...] }`, and a case names:

- `name`: one sentence saying what the case shows.
- `operation`: the operation's path after `/doorway/v1/`, such as `policy/grant`.
  `snapshot`, `catalog`, `devices`, `requests` and `update` are sent with `GET`, and every other with `POST`.
  A path that names no operation is a case too, of how such a request is refused.
- `only`: `"doorway"` for a case of what only a doorway serves: a `policy/route` that is carried out or refused for its route, `requests`, `requests/resolve`, `requests/grant-limited`, `devices`, `devices/announce`, `browser-state/export`, `browser-state/import`, `update`, a `policy/grant` that names a `proxy_device_id`, and a `policy/revoke` or `credentials/clear` of an account that holds a grant for a number of requests.
  The backend's test passes such a case over, and the doorway's and the front end's run it.
  A case that does not name it is run against all three.
  The backend has a route of its own at `policy/route`, which answers another shape than a doorway's when it writes a route and the same refusal for a service that is not known, so that refusal is a case for all three.
- `now`: the time the machine's clock reads while the case runs, as an ISO 8601 time in UTC, for a case whose answer depends on the time.
  A case that does not name it runs at the time it is run at.
- `body`: the request's body, or `null` for a read.
- `files_before`: the machine's files, by their names in its latchkey directory.
  A file whose content is JSON is given as the JSON value, and any other as a string.
  A file that is not named does not exist.
  The files a case may name are `permissions.json`, `permissions-format-version`, `config.json` and `proxyRules.json`.
  A case only a doorway is run against may also name a pending request (`permission_requests/v3/<request id>.json`), a verdict (`permission_requests/resolved/v1/<request id>.json`), the grants that hold for a number of requests (`limited_grants.json`) and the record of a connected desktop (`devices/<device id>.json`).
  A machine keeps those records in a directory of their own, outside its latchkey directory, and `devices/` stands for it.
  In a file, the string `"<policy>"` stands for the path of the machine's policy, which a request and a verdict name as their `target`.
  A case of a machine's browser state may also name the owner's choice about one (`browser_state_choice`), as its text, and the state itself (`browser_state.json.enc`).
  A machine keeps that state encrypted under a key of its own, so a case gives the state as the JSON it holds, and the test writes it under the machine's key and reads it back with it.
  A case of `update` may name the updater's own files, which are outside the latchkey directory too: `update/state.json`, `update/unfinished` and `update/last.log`, where `update/` stands for the directory the updater keeps its state in.
  A state file that a case gives as a string is one that holds no state.
  A case that names `now` holds each of those files as written at that time, but for the mark of an unfinished run, which is as old as the run the state names: the updater writes it when a run starts, and again when it takes one up.
- `accounts_before`: the accounts the machine's credential store holds, as `{ "service", "account" }`, each stored as a bearer token whose value does not matter.
- `status`: the status of the answer.
- `answer`: the answer's body.
  The string `"<any>"` stands for a value a case does not hold an implementation to, which is how a catalog's version, a refusal's sentence and the time a desktop was last heard from are written.
  So is how most services that are not registered ones are signed in to: that is what each implementation's latchkey says, and the backend's test runs a stand-in for it, which describes a few built-in services as latchkey does.
  What latchkey says of a service, and how an account of it is then connected, is held by the cases of `../sign_in.json`.
  The `browser_state` a `browser-state/export` hands out is written `"<any>"` too: it is encrypted anew each time, so no two answers hold the same bytes.
- `handed_out`: for a `browser-state/export` that hands a state out, the state its `browser_state` holds once it is opened with the `key` the body names.
- `files_after`: the files the case holds the machine to afterwards, written as `files_before` is, with `null` for a file that must not exist.
  A file that is not named is not looked at.
  A case of `update` also names here what the doorway wrote for the updater's unit, `update-request/request.env`, where `update-request/` stands for the directory the doorway writes it into, and what the doorway started, as `systemctl.calls`: the arguments of each run of `systemctl`, each run on a line of its own.
  Both are `null` in every case: the owner's read writes nothing and starts nothing.
  The second is no file of a machine's: the doorway's test runs a stand-in for `systemctl` that notes what it is run with.
- `accounts_after`: the accounts the store holds afterwards, when the case is about them.

A file is compared as the JSON it parses to, so its whitespace and the order of an object's keys do not matter, and the order of a list does.
The stamp of the policy's format and the choice about a browser, which are not JSON, are compared without the whitespace around them: a doorway writes a newline after each.
Every case is about a machine of its own: one credential store and one policy, in a machine's latchkey directory.
The doorway of every case was started from the package version `0.2.0`, which is what a case of `update` answers as installed.
The doorway of the user's computer, which keeps one policy for each local workspace's host and is told which one a request is about in the `X-Doorway-Host` header, has no case here, and its own tests hold it.
The policy of a case is in the format the desktop's own handlers write, which holds the grants for the user's computers beside the ones for third-party services.
A machine's own doorway takes the first kind out of such a policy as it starts, so the doorway's test runs each case against its operations over the policy as the case gives it, and not through a doorway that was started in its machine role.

The doorway's test sends each case that is not a read a second time, and holds the doorway to the same status, the same answer, the same files and the same accounts as after the first: a request to a remote machine may be sent again after a transport failure.
A browser state that is handed out twice is held to the same state under the key, and not to the same bytes.
A state that has to be trimmed before it is handed out is over 2 MiB, which no case spells out: `tests/browserState.test.ts` holds the doorway to the order it is trimmed in.
A case reads nothing from the network: each test stands in a network on which no server publishes a well-known document.
So the sign-in of an MCP server is held to the service's domain in every case, and what is answered for a server that publishes its endpoints is held by each implementation's own tests.

The expected values of a case every implementation is run against are written by the test in `apps/minds`, from the handlers that carry out the desktop's existing path, when it is run with `UPDATE_OPERATION_VECTORS=1`.
Those of a case only a doorway is run against, its `handed_out` among them, are written by the doorway's test, from the doorway's operations, when it is run with the same variable.
Each of the two leaves the other's cases as they are.
A case's inputs are written by hand.
