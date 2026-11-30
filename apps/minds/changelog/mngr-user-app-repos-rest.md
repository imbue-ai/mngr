An app link opens in Imbue Studio. `imbue-studio://install?git_url=...&branch=...`, which a published app's "Open in Imbue Studio" button carries, lands on a new install page with the trust checkbox the template page has and two actions: create a new workspace with the app, or add it to one of your running workspaces.

- Creating with an app makes the workspace from the default template exactly as a plain create does, so an Imbue Cloud create still adopts a pre-baked host, then installs the app as a step of its own in the create's progress. The cover over the new workspace says what the install came to above "Your workspace is ready!" and waits for Continue, where a plain create's cover lowers by itself, and the welcome chat's seed carries a turn saying so (with the installer's own words when the install fell short) and sends `/install-app <url>` when you sign in, to set the app up or try the install again. The workspace is created whatever the install comes to.

- Adding to a workspace installs the app there and starts a chat that sets it up. A workspace that lacks the GitHub permission to read the app goes straight to that chat, which asks for it; a workspace from before app installs is told it must be updated first.

- `POST /api/v1/workspaces` takes two new optional fields, `app_git_url` and `app_branch`, and the create operation reports the install as `app_install`. A workspace created that way, with no creation page to ask for its welcome chat, is seeded with the app's turn alone (and not as a first-run arrival), and that chat sends `/install-app <url>` the same way. A retry of such a create keeps its app. The `imbue-studio` skill describes both.

The workspace docs describe an app's dev repository and published repository.

The wait for a recovered workspace's system interface starts its time budget once it has a client to probe with, so a short budget on a slow machine no longer ends as "never probed" (which made `test_run_host_recovery_sequence_fails_and_reports_when_interface_never_answers` fail now and then).
