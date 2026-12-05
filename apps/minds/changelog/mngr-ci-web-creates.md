Web workspace creation on the CI tier, and the first release test that creates a workspace from the web client.

- The CI tier's `deploy.toml` has a `[web_workspaces]` block, so a CI env's connector serves `POST /hosts/claim`. No ref is committed: a release run states the template commit its pool is baked from, and an env deployed with none takes the app's pinned release tag. The tier keeps no sign-in sandbox pool.

- `apps/minds/test_web_workspace_e2e.py` creates a workspace from `<connector>/web` on a slice of the run's pool, checks its shell answers through the page, and destroys it from its settings. It runs in the snapshot stage on a `run_minds_release_tests` dispatch and skips on every other run.

- New fixtures for release tests in the snapshot stage: `release_e2e_pool`, `web_session` and `web_workspace`, with the web client's driving in `imbue/minds/testing.py`.

- `paired_default_workspace_template_ref` names the rule the snapshot build pairs a template branch by, and takes a preferred branch, which `materialize_paired_default_workspace_template_worktree` passes through.
