The web client can sign a workspace in to a service that only offers a browser sign-in (`specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md`).

- Approving a request, or connecting a service from the Permissions tab, opens a layer that shows a browser run by Imbue on Modal. You log in there, and the account is handed to the workspace's machine. The layer shows how long is left, offers the same browser in a tab of its own if the frame stays blank, and lets you try again after a failed login or a delivery that did not reach the workspace.

- Where the workspace's machine can keep a browser, "Remember this browser on this workspace" keeps it there for the next sign-in. A workspace on your own computer always signs in from an empty browser.

- The sentences that said the web client had no browser to sign in with are gone.

- `[web_workspaces]` in a tier's `deploy.toml` gains `auth_sandbox_image_id`, `auth_sandbox_pool_size`, `auth_sandbox_pool_regions` and `auth_sandbox_sweep_minutes`. The dev, staging and production tiers pool two sandboxes per region with a five-minute sweep and name no image yet, so sign-in sandboxes stay off until one is built.

- The web client's signing code follows the doorway's new padding above 64 KiB, and still reads an answer an older doorway padded by doubling.

- The desktop's browser sign-in uses the catalog-registration checks from `libs/mngr_latchkey`, with no change in behaviour.
