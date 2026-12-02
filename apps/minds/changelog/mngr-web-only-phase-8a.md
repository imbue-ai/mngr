A workspace's permission pages are computed in the app's front end, from two answers about the workspace's machine, and its machine is changed through one set of operations (`specs/web-desktop-consolidation/phase_8_owner_operations.md`, steps 8a and 8b).

- The Permissions tab and the dialogs for a third-party service's request and for a new connection are built in the front end from the machine's snapshot (its accounts, grants and routes) and its catalog (what its latchkey supports). The Python that computed them is gone, with the routes under `/ui/api/workspaces/<id>/permissions/` and the inbox's list and detail routes.

- The front end sends an operation to the doorway of the workspace's machine where the doorway names it, through `/ui/api/passthrough/machine/...`, and to the backend otherwise, at `/ui/api/workspaces/<id>/machine/<operation>`, which takes the same body and answers the same shape by the path the desktop has today.

- A request dialog opens at once. Whether each stored account still works is asked in the background, with a spinner beside the account, and the account gains "needs sign-in" when the answer says so.

- A browser sign-in can be cancelled while it runs, from the tab and from the dialog.

- Typed credentials stored from Add connection are checked with the service, as the dialog's already were; ones the service does not accept stay stored and say so.

- For a machine that runs a doorway, a browser sign-in is delivered as one account under a key made for that delivery, and this computer no longer reads the machine's key for it.

- A request that no stored account could ever serve is no longer denied as it arrives; its dialog offers Deny alone, as before.

- The Permissions tab asks this computer what it allows each time the tab is opened, so its notice that agents may not run commands on this computer follows the setting under Settings > This computer.

- The doorway of this computer is kept running when its gateway could not be built, and the Permissions tab of a workspace on this computer then says that this computer's gateway is not running, and why.

- New `GET /ui/api/this-computer` (this computer's device id, hostname and home directory, and whether commands and folder syncing are available here), `GET /ui/api/requests`, and the routes under `/ui/api/workspaces/<id>/machine/` for sign-in, a service's route, shared paths, requests, this computer's own grants (`device-grants`) and its agreement to carry a service's calls (`device-grants/route-agreement`). The folder-sync routes answer the syncs alone.

- For a remote machine whose doorway names `policy.route`, each computer keeps its own grants: shared paths, commands, the Studio API, and its agreement to carry a service's calls. A grant made on one computer is not a grant on another. This computer takes its existing grants over once, without asking.

- Such a machine keeps its agents' permission requests itself. They are filed with no computer connected and answered once, on the machine; the agent is told the verdict by a message in its chat. A request for a third-party service appears in the inbox of every computer that connects, and one for a computer's own feature on the computers it was addressed to.

- Approving a request for this computer's own feature turns the permission on for this computer and then records the verdict on the machine. When another computer or window had already denied the request, the permission stays on for this computer, and the page says so. For a shared path, a command or access to other workspaces it adds that the permission can be turned off in the workspace's Permissions.

- Where two workspaces share a name, a permission request is listed, counted and announced under the workspace it belongs to (the one on its host), and its notification opens that workspace.

- A service's route on such a machine is two steps: the computer's agreement to carry the calls, then the machine's route.

- The published `imbue-studio` skill's example of a request for access to another workspace sends `X-Latchkey-Device: *`, as the workspace template's `devices` skill asks of every permission request.
