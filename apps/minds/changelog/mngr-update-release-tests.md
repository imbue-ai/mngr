Release tests of a workspace's update, run end to end by the workspace's own agent.

- `apps/minds/test_workspace_update_e2e.py` updates a workspace from its Updates tab and waits for the workspace's own verdict, on a local Docker workspace, on an Imbue Cloud workspace driven from the desktop app (started from the tab once the AI account the tab asks for is connected, and scheduled then left to run with the app closed), and on a workspace created from the web client. They run in the snapshot stage on a `run_minds_release_tests` dispatch and skip on every other run.

- Each updates to a release that exists only inside the workspace, tagged `ci-update-target`, so nothing is pushed anywhere.

- The desktop app's end-to-end runtime, sign-in and Electron setup helpers moved out of `test_sync_e2e.py` and `test_snapshot_resume.py` into `imbue/minds/testing.py`, which also holds the Updates tab's driving. The `release_e2e_run` fixture skips a test outside a release run. The create driver opens the form as a signed-in account when given one (`drive_create_flow(account_id=...)`), which Imbue Cloud compute needs, and `sign_in_from_provider_chooser_list` signs in through a chooser opened on its list of providers.
