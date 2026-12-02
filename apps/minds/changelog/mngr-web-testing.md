An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is what the entries of those branches and of the phases under them in this directory describe, where the branches meet, and what testing the result turned up:

- The web client offers a machine's permissions, a browser sign-in in a sandbox, a machine's own update and the backups of a workspace together. It accepts an answer padded by doubling above 64 KiB and refuses one whose padding is not zeros.

- The web client asks the connector only who is signed in when it opens and on each poll (`GET /accounts/api/me`), and draws a spinner while it does. It read the account's plan and usage for that, which could take half a minute on a dev env; the page that shows them reads them now.

- The home page says what it is still reading ("Loading your workspaces...", "Loading workspaces shared with you...", "Loading your apps...") where it drew an account with nothing. The workspaces message says whether the shares have been listed (`is_shared_listing_read`). On the web the list is drawn before each workspace has been asked how it is. A request popup opened with no request named shows its spinner until the pending requests have been read, where on the web it said "You're all caught up" while the bell counted requests.

- On the web, a workspace opened by its address says what it is when there is nothing to load: a stopped one offers Start workspace and Back to workspaces, one that is stopping or starting says so, and an id the account's list does not hold says it may have been removed. Each was a blank page. The frame loads by itself once the workspace runs.

- The web opens nothing of an account whose email address is not verified (its gate goes to the check-inbox page and comes back), opens a workspace shared with the account without asking which account to go on as, and reads an answer of the connector's with no content (a 204) as an answer. Its notice for a failed sign-in handoff says the handoff failed and names a blocked session cookie as the usual cause.

- On the web, Escape puts away a popup the workspace opened: the popup takes focus from the workspace's frame and gives it back when it closes. A workspace created on the web stays under its cover until its first-run page is on screen.

- An app link (`imbue-studio://install`) and its install page are the desktop's; the web client has no such page. Adding an app is asked of this computer through the front end's computer client, and a create's app install is reported with the create's end.

- The desktop names a permission request after the workspace that asked for it, going by the request's host where it went by an agent id nothing held to that workspace (issue #3468). A request this computer's own gateway keeps is placed by the permissions file its filing agent's token names, so its dialog, its folder sync and its grant are the asking workspace's.

- An Approve or Deny whose answer never came back is read from the machine, and the dialog closes on a recorded verdict. A request that could not be read says so and offers to try again. Approve waits while the machine is asked whether the stored account it would use still works. "Remember this browser on this workspace" starts checked for a workspace whose owner was never asked.

- The share panel lists no row for the workspace's own owner, whose grant from Imbue Cloud read as "Hasn't signed up for Imbue Studio yet". A grant whose invitation could not be emailed says "Invite email failed: send the link to them yourself", a create refused at a plan limit of one says "1 running workspace", and the Updates page draws "Sign in, then try again." as emphasis, not between asterisks.

- Fields that take a credential's values, a storage's connection details, a workspace's name and colour or a version no longer have the browser's spellcheck on; the front end's lint refuses the text "false" for it.

- A new workspace's first chat is the workspace's own on the desktop too: the app seeds no welcome chat, and the creation page's `welcome-chat` route and the backend's seed are gone. The page enters the workspace when the create is done and keeps its cover up until the workspace reports its provider page or a chat of its own on screen (45 seconds at most). A create with an app passes `--hand-over-to-first-chat` to the workspace's installer; when the installer says the chat did not take the install's turn, the cover says the app is installed but its setup was not started, with the reason behind "See details".

- The app's backend lets the exit signals behind the first do nothing. A handler run inside the first could wait forever on a lock it held, so the backend never stopped and the next launch refused to start beside it.

- `apps/minds/scripts/stop_local_workspaces.py` asks a running app, over its same-machine socket, to stop the workspaces running on this computer; `just minds-stop` runs it, since a quit by signal stops none. The desktop app doc names the quit-time requests by the paths they are served at.

- The smoke suite runs against a dev env (`just minds-smoke dev-<you>`), reading the env's persistent account from `smoke_account.json` beside its `client.toml`; `MINDS_SMOKE_TEMPLATE_DIR` creates from a template checkout's branch on Imbue Cloud. `docs/testing-overview.md`, section 1.10, describes it. The four environment variables that decide what a dev launch creates from are named once, in `desktop_client/workspace_defaults.py`.

- The dev setup guide and the pool hosts runbook describe a `just minds-start` first run, launching against a pool baked from a template worktree, and when a bake rebuilds the doorway's package. The environments and Vault docs name an env's state root, and the deploy notes name the rotation sweep's index migration as 076.

- Tests: the hosted web's release tests follow what it does now (no master password asked of a verified account, the check-inbox page after sign-up); the latchkey end-to-end test accepts the bridge firewall the doorway's package loads; the sync end-to-end tests set backups up through the Backup page's form; the Electron tests' display is exported to each test, where every one after the first failed with "Missing X server or $DISPLAY"; the Electron runner kills what is left of Electron's process group, which had kept the app's socket; and the sealing rule's shared cases cover the action that names a doorway's answer key.
