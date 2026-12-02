The backend calls a workspace's HTTP routes where it ran a command in the workspace, for a workspace whose template serves them. Nothing a user sees changes, and a workspace on an older template is handled as before.

- The backend asks a workspace's status which operations it serves, keeps the answer for up to ten minutes, and drops it when an update of the workspace lands. It calls a route only for an operation the status names, and runs the existing command otherwise. A route that answers a failure is reported, with no fall back to the command.

- Sharing: reading the share state, and writing the grants and each granted account's identity.

- Profile: writing the profile snapshot and the user's timezone.

- Backups: setting up and removing the backup credentials, and turning verification on or off. Where the workspace serves the route, the repository is initialised in the workspace, and the desktop no longer runs `restic init` for it. The desktop keeps the credentials it sent as a pending copy until the workspace reports the repository ready, and only then as the workspace's canonical copy, so nothing that writes the canonical copy back into a workspace can hand it credentials for a repository that was never initialised.

- Updates: reading the update state, starting an update, arming, refreshing and cancelling the schedule, skipping a version, dismissing a run's note or outcome, and reading whether a running update is alive. The workspace's version comes from its status where the status names one.

A new release test, `test_workspace_routes_alignment.py`, holds the backend's client to the template's checked-in description of the routes.

The release procedure (`docs/deploy/ops/app-release.md`, steps 6b and 7) freezes the template's description of its workspace routes in the commit it tags, and checks the copy before tagging.
