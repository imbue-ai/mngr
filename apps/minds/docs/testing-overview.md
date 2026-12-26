# Imbue Studio testing overview

This is a map of every kind of test the Imbue Studio app has, where each kind runs, and
a backlog of end-to-end (e2e) tests worth adding -- with emphasis on tests that
fit the modal-snapshot CI stage (a pre-baked workspace-in-Docker image that lets
e2e tests fan out in parallel through offload).

The test taxonomy and locations follow the repo `style_guide.md` ("Types of
tests"): unit (`*_test.py`), integration (`test_*.py`, unmarked), acceptance
(`@pytest.mark.acceptance`), release (`@pytest.mark.release`), and smoke
(`@pytest.mark.smoke`, see 1.10). Imbue Studio adds a few app-specific markers
(below).

Tests that verify a behavior unit declare it with the
`witnesses(coordinate, partial=...)` marker: the coordinate names a unit in the
behavior corpus under `apps/minds/behaviors/`, and `partial=` notes what the test does
not cover. The marker is registered in the shared pytest settings, so any
project in the monorepo can use it; the behaviors skill
(`.agents/skills/behaviors/SKILL.md`) defines the convention,
`behaviors.md` (in this folder) covers the CLI, and
`uv run mngr behaviors matrix --root apps/minds/behaviors` reports per-unit coverage
from the markers.

## Part 1 -- Where the tests live and where they run

### 1.1 Python unit / integration tests (`*_test.py`)

~80 files under `apps/minds/`, all unmarked, collected by the default offload
run. By area:

- **CLI** (`imbue/minds/cli/`): `_activated_env_test.py`, `env_test.py`,
  `paid_test.py`, `pool_test.py`, `run_test.py`.
- **Config** (`imbue/minds/config/`): `data_types_test.py`, `loader_test.py`.
- **Desktop client** (`imbue/minds/desktop_client/`): ~45 files -- auth, server,
  the `/api/v1` surface (`api_v1_test.py`), backup/restic, latchkey
  (`latchkey/.../*_test.py`), recovery, templates, workspace ops, SSH grants
  (`workspace_ssh_test.py`), etc. Note `test_desktop_client.py` is, despite its
  `test_` prefix, a large **unmarked** Flask route suite (~140 functions).
- **Envs** (`imbue/minds/envs/`): `docker_cleanup_test.py` (the only `envs` test
  carrying `@pytest.mark.docker`/`docker_sdk`), plus `generation_test.py`,
  `health_check_test.py`, `provisioning_test.py`, `recover_test.py`,
  `secret_lifecycle_test.py`, `vault_reader_test.py`, and providers tests.
- **Utils / misc**: `bootstrap_test.py`, `build_info_test.py`, `main_test.py`,
  `utils/*_test.py`, `scripts/build_test.py`.
- **Ratchets**: `imbue/minds/test_ratchets.py` (~65 `test_prevent_*` checks,
  `ratchet_scan(_DIR)`, which loads their file scan during setup).

### 1.2 Marked Python suites (`test_*.py`)

| File / test | Marks | What it exercises |
|---|---|---|
| `test_aws_workspace_release.py::test_aws_workspace_runs_in_runsc_container_on_ec2` | `release`, `timeout(900)`, skip unless AWS creds + `MNGR_AWS_RELEASE_TESTS=1` | Provisions a real EC2 instance, asserts the agent runs in a runsc/gVisor container. Costs money. |
| `test_snapshot_resume.py` (17 tests) | each `minds_snapshot_resume` + `docker` (+ `rsync` on the two Electron tests) + per-test `timeout` | Most assert against a Modal-snapshot sandbox (pre-baked, stopped DEFAULT_WORKSPACE_TEMPLATE workspace container): resume sanity checks, the backup-update chat gate against a stand-in agent held RUNNING, the backup-service check/update/force-update converge loop (real supervisord + `official`-remote tag fetch from GitHub), the backup enable / env-repair / destination-change flow (real minds-side restic provisioning + `mngr exec` injection; installs a pinned restic on the sandbox host when the image lacks the bundled one), and the in-place backup restore (the real restore worker + workspace script: pinned-restic install, safety snapshot, sync restore, services back). `test_create_workspace_and_sign_in_via_modal_then_chat_via_electron` reuses the snapshot image's warm Electron/Playwright/Xvfb toolchain to drive the real Electron app: it creates a fresh local Docker DEFAULT_WORKSPACE_TEMPLATE workspace (which boots with no AI credentials, under the app's cover and then its own first-run provider page), waits for the cover to lower itself, signs in from the provider page's Anthropic tile (the API-key path of the chooser the tile opens) with a raw API key (needs `ANTHROPIC_API_KEY`), presses Next, moves the chat the desktop opens on to Haiku (the cheapest model its picker offers) through the endpoint the picker posts to, sends the chat a message, and asserts Haiku answers it. It runs under a minds root of its own, so its containers never share the snapshot workspace's name prefix, and removes them in `finally`. `test_workspace_stops_and_starts_from_the_home_page_via_electron` creates one more fresh local Docker workspace the same way, under a root of its own, leaves its provider page with Skip, and stops and starts it from the home page: it presses the row's Stop control (agreeing to the question it asks) and then its Start control, compares what the page shows with what Docker runs at each turn, and requires the desktop and a chat's page to come back when it presses the row again. It sends no message, so it needs no AI key. Both share their driver with `desktop_client/e2e_workspace_runner.py`. Only via `just test-offload-minds-snapshot`; locally, `just minds-test-electron` runs the create and chat test and `just minds-test-electron-stop-start` the stop and start one. See 1.5. |
| `test_workspace_programs_e2e.py` | `minds_snapshot_resume` + `docker` + `timeout(600)` | Runs workspace programs inside the snapshot's real DEFAULT_WORKSPACE_TEMPLATE workspace container, through the same zip-application command the app ships them with: the backup gate probe answers without a `gate_error`, and the update program's refreshing `read` installs its own archive as `dispatcher.pyz` and the cron line, whose `tick` then runs from that archive. Only via `just test-offload-minds-snapshot`. |
| `test_workspace_update_e2e.py` (4 tests) | `minds_snapshot_resume` + `timeout` (+ `docker` and `rsync` where the test uses them) | A workspace's update, run by its own agent from start to finish: started from the Updates tab on a local Docker workspace, on an Imbue Cloud workspace through the desktop app (also scheduled and left to run with the app closed), and on a workspace created from the web client, each to a release that exists only inside the workspace (`ci-update-target`, which a release run's pool bake plants in every slice). The desktop Imbue Cloud test first presses Schedule with no AI account, requires the tab's sign-in answer, and connects the account from it. Each update is an agent run of five to ten minutes, so the file runs on `run_minds_release_tests` dispatches alone and skips on every other run. Only via `just test-offload-minds-snapshot`. |
| `test_files_e2e.py::test_files_shows_a_file_of_each_type_its_behaviors_name` | `minds_snapshot_resume` + `docker` + `rsync` + `timeout(1700)`; skips unless a release run (`release_e2e_run`) | Witnesses the `files/` behaviors, one scenario per file type Files shows. Creates a fresh local Docker workspace through the real Electron app (no AI key), writes a sample of each file type into its container, opens the file's view page in a Files window, and waits until the page shows the content. Each type is a subtest named for the behavior it witnesses. Runs via `just test-offload-minds-snapshot` on `run_minds_release_tests` dispatches; locally, `just minds-test-electron-files`. See 1.11. |
| `test_sse_redirect.py::test_sse_redirect_on_done` | `release` | Werkzeug server + Playwright; verifies the creating-page SSE stream delivers `done` and the JS redirects. No Docker/agent. |
| `imbue/minds/test_claude_version_alignment.py::test_claude_code_version_matches_default_workspace_template_pin` | `release` | Checks the Claude Code CLI pin matches the DEFAULT_WORKSPACE_TEMPLATE pin. |

### 1.3 Deployment-test suites (`deployment_tests/`)

An importable helper package, excluded from all offload runs and `test-quick`;
driven only by `just minds-test-deployment` and siblings (orchestrator
`apps/minds_admin/scripts/test_deployments.py`). Every test here carries
`@pytest.mark.release` (so it is part of the shared release suite, discoverable
by tag) in addition to its capability mark; all Imbue Studio release tests run from
the Imbue Studio jobs of `ci.yml` (1.5), never from the mngr release workflow, which
excludes the whole `apps/minds` tree by path.

- `@pytest.mark.minds_deployment` (each mints its own ephemeral CI env):
  `test_deploy_new_version`, `test_deploy_auto_rollback_on_broken_healthcheck`,
  `test_deploy_then_destroy_round_trip`.
- `@pytest.mark.minds_services` (run against a pre-stood-up shared env):
  `test_logged_in_routes`, `test_litellm_spend_tracking_via_local_workspace`
  (currently `skip`), plus the remote-workspace pool tests
  (`test_pool_lease`, `test_pool_fast_path_create`,
  `test_pool_slow_path_create`, `test_machine_resize`,
  `test_workspace_stop_start`), which lease real pre-baked bare-metal
  slices -- the release dispatch pre-bakes them onto the standing CI boxes
  (see `specs/remote-workspaces-in-ci.md`). `test_web_workspace_e2e.py`
  creates a workspace from the hosted web client (`<connector>/web`) on one
  of those slices, checks its shell answers through the page, and destroys
  it from its settings. It needs the run's baked pool, `ANTHROPIC_API_KEY`
  and Playwright's Chromium.

  A release dispatch runs these tests in the `test-minds-services` job, beside
  the snapshot stage, as four shards that run at once. Each shard has a runner
  of its own and runs its tests one at a time:

  - `litellm`: `test_litellm_via_workspace.py`, which builds a local Docker
    workspace on the runner.
  - `pool-create`: `test_pool_slow_path_create.py`,
    `test_pool_fast_path_create.py` and `test_pool_lease.py`.
  - `stop-start`: `test_machine_resize.py` and `test_workspace_stop_start.py`.
  - `rest`: every other `minds_services` test file in
    `apps/minds/deployment_tests/` but the two the final job runs (below), so
    a new test file lands there by default. Only this shard installs Chromium.

  A `minds_release_test_filter` that selects no test of a shard leaves that
  shard green. The shards are there to keep a full release run well under an
  hour: one at a time on one runner, these tests took 37 to 43 minutes of a
  run of about 80.

  No shard runs `test_web_workspace_e2e.py` or `test_backup_retention.py`. The
  `test-minds-web-create` job runs them after the snapshot stage and every
  shard have ended, each in a step of its own. The web create comes first, so
  that it boots with nothing beside it (1.6, "How long a web create takes").
  `test_backup_retention.py` follows it because its reap test asks the
  connector for a reap of the whole env with no waiting window
  (`POST /admin/sweep/backup-retention?window_seconds=0`), which purges every
  account's fresh tombstones, so it must not run while another test is in
  flight.

  The five pool tests lease from slices the dispatch bakes for them on the
  second CI box, and the snapshot stage's tests and every web create lease
  from the first box's (`deployment_tests/README.md`, "Remote-workspace (pool)
  tests").

### 1.4 JS / Electron tests (`apps/minds/test/`, `apps/minds/frontend/src/`)

The two unit suites below run from `just test-minds-js`, wired into CI as the
**`test-minds-js`** job (see 1.5). Neither is reachable from pytest, so that job
is the only thing that runs them. It does not run the Playwright specs.

- **Node unit** (`test/unit/*.test.js`): `node --test` suites for the pure
  Electron-shell helpers (startup routing, the loading document's intro
  schedule, surface routing, deeplinks, session persistence, log handling,
  platform roots, the data-directory migration, the embed contract, release
  channels) and for the `paths.js` export surface the Electron-only modules
  consume. Run alone via `pnpm test:unit`.
- **Frontend unit** (`frontend/src/**/*.test.ts`): vitest suites for the SPA's
  models and views, rendered without a DOM through the `renderRoot` helper in
  `frontend/src/testing.ts`. Run alone via `pnpm -C frontend test`.
- **Playwright e2e** (`test/e2e/`, `playwright.config.js`, `pnpm test:e2e`;
  `test/e2e/README.md` covers running them), six specs:
  - `macos-launch.spec.js` -- launches the installed `/Applications/Imbue Studio.app`
    via the `mindsApp` fixture and asserts it reaches a usable landing page.
  - `macos-lifecycle.spec.js` -- the installed app's macOS windowless states:
    with no window open, a dock reopen, a deeplink, a backend crash, or a
    window closed mid-startup still leads to a window showing the app's real
    state.
  - `link-routing.spec.js`, `context-menu.spec.js`,
    `client-permission.spec.js` (the microphone gate) and `intro.spec.js` (the
    loading document's intro handshake, visible and hidden) -- launch this
    checkout's Electron on a small harness entry, with no backend.

  CI runs only the two `macos-*` specs, in the `macos_launch` job of
  `minds-launch-to-msg.yml` (see 1.5). The other four run by hand;
  `just minds-test-electron-menu` runs `context-menu.spec.js`. The legacy
  renderer-contract specs were deleted with the pre-SPA shell scripts they
  drove.

### 1.5 CI map

`.github/workflows/ci.yml` (push to main + all PRs):

- **`check-changelog`** -- changelog gate.
- **`test-minds-js`** -- `just test-minds-js`, on PRs only and only when
  `apps/minds/electron`, `apps/minds/test/unit`, `apps/minds/frontend`, a
  JavaScript file of `apps/minds/scripts` (the node units load some of them),
  `apps/minds/package.json`, `apps/minds/pnpm-lock.yaml` or
  `apps/minds/todesktop.js` changed, or one of the files outside these that the
  suites read or are generated from, which the job's `js-diff` step lists (the
  backend's `desktop_client` models and each tier's committed `client.toml`
  among them). The lockfile counts because
  `electron-updater` is pinned exactly, so moving it need not touch
  `package.json`. Node toolchain, so it runs on the orchestrator rather than in
  an offload sandbox.
- **`test-offload`** ("Unit + Integration Tests") -- `just test-offload`. Filter:
  `not acceptance and not release and not flaky and not sdk_live and not
  minds_deployment and not minds_services and not minds_snapshot_resume and not
  smoke`, plus a retrying `flaky` group.
- **`test-offload-acceptance`** ("Acceptance Tests") -- `acceptance and not
  docker and not docker_sdk and not minds_deployment and not minds_services and
  not minds_snapshot_resume and not smoke`; pre-creates a shared Modal env.
- **`test-docker`** -- real Docker daemon on a GitHub runner; `(docker or
  docker_sdk) and not release and not minds_snapshot_resume`.
- **`test-minds-linux-install`** -- the public-repo developer bootstrap: runs
  `apps/minds/scripts/install-linux.sh --yes --no-launch --skip-docker` from
  the checkout on a stock `ubuntu-latest` runner, then asserts the pinned
  Node and pnpm, the Electron dependencies, the bundled git at its pinned
  version, the built UI bundle, the `~/.local/bin/studio-desktop` launcher,
  `uv run minds run --help`, and that the checkout's Electron starts
  (`electron --version`, which aborts where Chromium could sandbox nothing:
  the installer's AppArmor profile is what lets it on such a runner).
  Everything it touches is public, so the same job runs in the public-mirror
  overlay workflow.
- **`build-minds-snapshot` + `test-minds-snapshot`** ("Minds Snapshot Resume
  Tests") -- the modal-snapshot stage (see below). All `minds_snapshot_resume`
  tests run here, including the Electron create+chat test (which reuses the
  snapshot image's baked Electron toolchain) -- there is no longer a separate
  `test-docker-electron` job.
- **`test-minds-services`** (manual only -- `workflow_dispatch` +
  `run_minds_release_tests`) -- the `minds_services` tests, against the
  per-run env and pool `build-minds-ci-env` stood up, in four shards that run
  at once beside the snapshot stage: `litellm`, `pool-create`, `stop-start`
  and `rest` (1.3).
- **`test-minds-web-create`** (manual only, on the same dispatch) -- starts
  once `test-minds-snapshot` and `test-minds-services` have ended. Runs
  `deployment_tests/test_web_workspace_e2e.py` by itself, then
  `deployment_tests/test_backup_retention.py`, which no other test may run
  beside (1.3), then checks how long every web create of the run took (1.6,
  "How long a web create takes").
- **`cleanup-modal-environments`** -- sweeps old Modal test envs + leaked
  snapshot images.
- **`cleanup-minds-ci-envs`** (manual only, with `test-minds-release`) --
  destroys every `ci-<timestamp>` env older than an hour that still has a
  Modal environment, a Neon project or a SuperTokens app: the envs a failed
  or cancelled run left behind. It fails when it cannot destroy one, since
  nothing else will.
- **`test-minds-deployment`** (manual only -- `workflow_dispatch` +
  `run_minds_release_tests`) -- the `minds_deployment` group via the
  deployment orchestrator (each mints + destroys its own ephemeral ci env).
- **`test-minds-release`** (manual only, on the same dispatch, beside
  `test-minds-deployment`) -- the plain Imbue Studio `@release` tests that
  need no ci env, selected by tag: `-m 'release and not minds_deployment and not
  minds_services and not minds_snapshot_resume and not smoke'`. That is where
  `test_claude_version_alignment.py`, `test_sse_redirect.py` (Chromium installed
  in-job), and `test_aws_workspace_release.py` (skips without AWS opt-in) run.

`.github/workflows/release-tests.yml` (`workflow_dispatch`, and called by the mngr
release pipeline in `publish.yml`) -- the *mngr* release suite only. Its jobs
exclude the whole `apps/minds` tree by path (`--ignore apps/minds`); all Imbue
Studio release tests run from the `ci.yml` jobs above:

- **`test-mngr-release-docker`** -- `(docker or docker_sdk) and release`, with
  `--ignore apps/minds`.
- **`test-mngr-release`** -- the `release` suite with `--ignore apps/minds`,
  matrixed `[ubuntu, macos] x group 1..12` (pytest-split).
- **`test-claude-internals-latest`** -- `release and harness_internals(harness='claude') and not flaky`
  against the latest Claude Code instead of the pin, on `[ubuntu, macos]`.

`.github/workflows/minds-smoke.yml`: the smoke workflow -- validates the
published artifact against the deployed production environment after a deploy of
the tier services to production. It gates nothing; a failure alerts Slack. See
1.10 for its target, trigger, jobs, and credentials.

`.github/workflows/minds-launch-to-msg.yml`: builds the `.app` via ToDesktop,
runs `scripts/launch_to_msg_e2e.py` (Python launch-to-first-message + Slack), and
a parallel job runs `macos-launch.spec.js` and `macos-lifecycle.spec.js`. Both
inputs (`commit_sha` for mngr, `template_ref` for default-workspace-template)
accept a full 40-char SHA, branch, or tag; a ref is frozen to its SHA once at
run start, and that frozen SHA is what gets built (mngr) and what the agent is
created from (DEFAULT_WORKSPACE_TEMPLATE) -- the SHAs in the slack message and
step summaries are exactly what ran, even if the ref moved mid-run.

### 1.6 The modal-snapshot stage (the "new" parallel-in-offload e2e stage)

This is the `build-minds-snapshot` -> `test-minds-snapshot` job pair. Its whole
point is that **expensive workspace-in-Docker creation happens once per run**,
then cheap test sandboxes fan out from the baked image.

- **Build** -- `scripts/snapshot_minds_e2e_state.py` builds a Modal image with a
  warm Electron/Playwright/Xvfb + Docker-in-Docker toolchain, creates a sandbox with
  `experimental_options={"vm_runtime": True}` (true-VM runtime, so
  `/var/lib/docker` survives `snapshot_filesystem()`), starts `dockerd`, calls
  `e2e_workspace_runner.create_workspace_via_electron` directly (no pytest, **no**
  `mngr destroy`), then `docker stop`s for a deterministic stopped state, and
  snapshots the filesystem. The image id is recorded in a Modal-Dict cleanup
  ledger.
- **Test** -- `just test-offload-minds-snapshot "<image_id>"` ->
  `offload -c offload-modal-minds-snapshot.toml run --override-image-id <id>`.
  The config boots straight from the override image (no Dockerfile/post-patch),
  `cpu_cores=4.0`, `memory_gb=8`, `vm_runtime=true` (must match the producer),
  one `[groups.all]` with `filters="-m 'minds_snapshot_resume' -c pyproject.toml"`,
  and `[framework].paths` scoped to the files that carry the mark so local
  discovery takes seconds instead of a ~90s full-monorepo collection.
  `max_parallel=20`. The image is deleted on success. Both jobs are gated by the
  `DISABLE_MINDS_SNAPSHOT_CI` repo variable and skipped on fork PRs.
- **Currently runs:** every `minds_snapshot_resume` test in
  `test_snapshot_resume.py` (resume sanity checks, the Electron create+chat
  round-trip, the stop and start from the home page, the backup-update chat
  gate, the backup-service check/update and enable/repair/destination-change
  flows, and the in-place backup restore) and `test_workspace_programs_e2e.py` (a workspace program
  run in the real workspace). Run a single one locally with
  `MINDS_SNAPSHOT_TEST_FILTER=<test_name> just test-offload-minds-snapshot <image-id>`
  (the value is a pytest `-k` expression), or in CI via the
  `minds_snapshot_test_filter` workflow_dispatch input on ci.yml;
  mint an image id manually via `uv run python
  scripts/snapshot_minds_e2e_state.py`.

The `ANTHROPIC_API_KEY` is pulled from Vault for the test job (so the agent can
actually run), but these tests do **not** require an imbue_cloud login.

**How long a web create takes.** A release run holds its creates from the web
client to a time. Three of its tests create a workspace there, all through
`create_workspace_from_web` (`imbue/minds/testing.py`), which times each create
from the click on Create to the workspace's first page: its provider page
drawn, with the client's cover gone, the cover's fade included. The wait looks
for the workspace twice a second, so a time is late by half a second at most.
Connecting the AI provider afterwards is the test's own work and is not timed,
and no workspace is created for the measurement.

Two of the three creates are made in this stage (the web update and the web's
Settings journey), within a second or two of each other and while other tests
lease workspaces on the same CI box. The third, the web create and destroy
(`deployment_tests/test_web_workspace_e2e.py`), is made by the
`test-minds-web-create` job, which starts once this stage and every shard of
the services tests (1.3) have ended and runs that test before anything else,
so that one create of every run boots with nothing beside it.

No test can judge the run, since each sees only its own create. Each create
writes its time to a file of its own (`web_create_timing_<id>.json`): in its
sandbox's `.test_output/`, which offload downloads under `test-results/` and
this stage uploads in its `test-results-minds-snapshot` artifact, or, for the
create made alone, in the directory `test-minds-web-create` names with
`MINDS_WEB_CREATE_TIMINGS_DIRECTORY` (`test-results/services/.test_output/`),
which that job uploads as `test-results-minds-web-create`. That job downloads
this stage's artifact into `test-results/` before it runs the create's test,
and fails if that test was skipped and left no time. Its "Check how long the
web creates took" step (`scripts/check_web_create_timings.py`), which follows
the job's tests, reads them all. It fails the run unless **at least one create took under 25 seconds**
and **their average is under 30 seconds**, and it adds every create's time and
those two figures to the job's summary page whether it passes or fails. The
limits are in `imbue/minds/utils/web_create_timings_testing.py`. A run that
misses them with every test green means web creates have become slower, and
the summary says by how much; raising a limit is a decision about how slow a
create may get, not a fix for that run.

The limits date from December 2026 and from what release runs measured then.
Two things decide a create's time on a release run's env, whose connector
answered as fast as a dev env's in every run:

- **What boots beside it.** The slices this stage's tests and the web creates
  lease are all on one CI box (8 cores); the services tests that lease one
  lease on the other box (1.3).
  While all three creates were made in this stage, a workspace that booted
  beside the others reached its share gateway about four seconds later than
  one that booted alone, and two such runs took 22.4, 25.9 and 34.1 seconds,
  and 22.4, 23.4 and 26.4. That is why one create is made alone.
- **Its certificate.** A claim proves the workspace's domain to a certificate
  authority through a DNS record, and waits for the record to be published in
  steps of three seconds. A create made alone took 18.4 seconds when the
  record was out after one step and 23.5 when it took two; across seven
  creates it was out after one step three times, after two three times, and
  after three once.

So the first limit, 25 seconds, is what a create made alone takes when its
record needs one step more than the least, and with that step no slower boot
fits under it. A limit of 22 seconds, which a create with a prompt certificate
meets with room, would fail about every other healthy run on the certificate
alone.

- Only a create that reached its first page is counted. A create that failed
  has no time, and its test's failure already fails the run. A test that runs
  more than once counts once for each create that got there.
- A create counts once however often its file comes back. A sandbox keeps its
  `.test_output/` from one batch to the next and offload downloads all of it
  after each batch, so `test-results/` can hold a create's file several times;
  the check reads each file name once.
- A run that recorded no create fails, since it measured nothing. A dispatch
  narrowed with `minds_snapshot_test_filter` or `minds_release_test_filter` is
  the exception: one that made no web create passes, and one that made some is
  judged on those, which a filter that leaves out the create made alone makes
  harder to pass.
- A time that cannot be read fails the run, naming its file.
- To judge a finished run by hand, download its `test-results-minds-snapshot`
  and `test-results-minds-web-create` artifacts into one directory and run
  `uv run python -m scripts.check_web_create_timings --results-dir <directory>`.

### 1.7 Fixtures available for new tests

- **Modal snapshot** (`apps/minds/conftest.py`): the session-scoped
  `running_workspace` fixture (returns an `imbue.minds.testing.RunningWorkspaceContainer`
  after starting the snapshot's stopped containers + waiting for
  `system_interface`; the workspace is chosen from the container states the
  sandbox recorded at resume, `snapshot_container_states`, never from whatever
  the daemon lists later). Run a workspace program inside it with
  `run_workspace_program_in_container` (`imbue/minds/testing.py`), and a shell
  command with `exec_in_workspace_container`. `test_snapshot_resume.py` adds the
  module-autouse `_ensure_dockerd_after_snapshot_resume`. Use marks
  `minds_snapshot_resume` + `docker`, and add a new file that carries the mark to
  `[framework].paths` in `offload-modal-minds-snapshot.toml`.
- **Live Electron workspace** (driver, not a fixture):
  `imbue/minds/desktop_client/e2e_workspace_runner.py` --
  `create_workspace_via_electron`,
  `resolve_default_workspace_template_path`, `ensure_minds_env_defaults`,
  `find_free_port`. `resolve_default_workspace_template_path` only finds the
  DEFAULT_WORKSPACE_TEMPLATE worktree;
  `materialize_paired_default_workspace_template_worktree`
  (`desktop_client/default_workspace_template_worktree.py`) creates it, as
  `just minds-test-electron` and the CI snapshot bake do first. The driver has
  no destroy helper: each caller owns its own cleanup (the Electron test
  removes its root's containers in `finally`).
- **A release run's env, from the snapshot stage** (`apps/minds/conftest.py`): `sync_e2e_env`
  (the per-run CI env's coordinates, or skip), `sync_e2e_account` (a verified, paid account for one
  test), `release_e2e_pool` (what the run's bake stamped on its slices, or skip), `web_session` (a
  browser signed in to the env's web client as that account) and `web_workspace` (a workspace
  created from the web on a slice of the run's pool, with its AI account connected, destroyed
  afterwards). The web client is driven through `imbue/minds/testing.py`, whose
  `create_workspace_from_web` is the one way a test creates a workspace there: it records how long
  the create took, which the run is then held to (1.6, "How long a web create takes"). A test that
  uses these runs only on a `run_minds_release_tests` dispatch, which is what forwards the env
  into the sandboxes; add its file to `[framework].paths` in `offload-modal-minds-snapshot.toml`.
  `test_web_workspace_e2e.py` (1.3) uses them too, on the runner of `test-minds-web-create`, which
  exports the same variables.
- **The Settings pages** (`apps/minds/test_settings_e2e.py`): three journeys of that kind, each on a
  workspace of its own, that change one setting after another and read where each is kept: the
  desktop app on a local Docker workspace (read through its container), the desktop app on an Imbue
  Cloud workspace leased from the run's pool (read through the app's own `mngr exec`), and the web
  client on a web-created workspace (read from the workspace's own routes, through the page that
  frames it, since such a workspace gives a test no shell). Every setting is a subtest, so a new
  setting is one more step of the journey whose client and workspace it needs, not a new test with
  a workspace of its own. The two Imbue Cloud journeys each lease a slice of the first CI box's pool,
  which `minds_pool_slice_count` counts. A fourth test in the file is about what the web leaves out: a
  local Docker workspace created under an account, which the web client lists as one it can open
  and offers no restart, resize or removal on.
- **Deployment/services** (`deployment_tests/conftest.py`): `shared_env(role)`,
  `verified_user`, `ephemeral_env`, `signup_email` (section 1.10, "The test inbox").
- **General Imbue Studio helpers** (`imbue/minds/testing.py`): `make_git_repo`,
  `init_and_commit_git_repo`,
  `stub_mngr_host_dir`, `extract_response`; `desktop_client/testing.py`
  (`restic_backup_a_file`); `utils/testing.py` (`RecordingMngrCaller`);
  `latchkey/testing.py` (`FakeLatchkeyGatewayClient`, `build_fake_gateway_client`).

### 1.8 Sleep/wake handling (manual, real laptop)

What the app does in the minutes after a laptop wakes cannot be checked in CI.
`scripts/sleep_wake_drill.py` stages the incident against running apps on a
spare Mac and reports what each did; see `sleep-wake-drill.md` (in this
folder).

### 1.9 Multi-device tests by hand (extra env roots on one machine)

A "second device" for a sync or sharing check is a second env root on the
same machine, made with `minds-admin env activate --create dev-<you>-b` and a
copy of the first root's `client.toml`, driven by its own `minds run`. Two
rules keep that from corrupting the workspaces under test:

- **One instance per env root, and never two roots signed in to the same
  account against the same workspaces at once.** Each root's `mngr latchkey
  forward` supervisor provisions the same remote machines, and the last pass
  overwrites the desktop-owned latchkey secrets on them while only one
  supervisor holds the tunnel they are checked against, so the agents there
  lose their permission channel with "Unauthorized". Run the second device
  only for the step that needs it.
- **Stop a root completely when its step is done.** `just minds-stop` stops
  the backend and, with it, the supervisor it owns; a supervisor an older
  build or a crash left holding the root is stopped by
  `uv run minds-admin env stop-local dev-<you>-b` (backend plus supervisor);
  `--list-only` reports what still holds a root without stopping it.

### 1.10 Smoke tests (`apps/minds/smoke_tests/`)

Smoke tests drive a real build end to end against a deployed tier. In CI they
run after a deploy and never gate; a release runs the same suite by hand against
staging as one of its checks. The repo `style_guide.md` ("Types of tests" ->
"Smoke Tests") holds that definition. This section is the operational half: what they target, what
triggers them, how their CI jobs are segmented, which credentials they hold, and
how to run them. The decisions behind the first shape are recorded in
`specs/minds-smoke-tests/spec.md`.

**The first shape.** One journey, driven through the installed Imbue Studio app
against the production backend, from a fresh install's first run on: launch the
published build and reach its first-run sign-in page; sign in to Imbue Cloud
from that page, completing the hosted login page in the test's own browser; let
the app create the account's first Imbue Cloud workspace by itself and wait for
its cover to lower itself; connect the account's AI provider on the workspace's
provider page and press Next;
check that its CPU stays low at rest, then run default-workspace-template's CI
test suites inside it and its OOM drill (see "An idle workspace's CPU", "The
template's CI suites in the workspace" and "The template's OOM drill in the
workspace" below);
send the chat a prompt that builds a hello-world scaffolding app (a web server
with a route that answers 200, registered as a workspace app; the prompt is
optimized to be minimally expensive while still building that server); stop the
workspace from the home page and start it again (see "Stopping and starting the
workspace" below); open the app's route through the share the create turned
on, and assert the 200 (the visitor is the owner); when the run names an
address, grant the workspace to it from the Sharing page (see "Granting the
workspace" below -- opening the share as a granted visitor is a later
scenario); turn sharing off from within the app as the original user; destroy
the workspace.

Beside the journey, two cheaper tests:

- **Signup** -- completes the half of signup that production allows automation
  to drive: a throwaway account minted by the `setup` job verifies its email
  through the test inbox (below), and the download page then lists installers. Production's
  signup form has Turnstile and the signup-code waitlist on, so automation does
  not drive the form itself; the two accounts (one persistent, one throwaway)
  are the accepted shortcut.
- **Read-only probes** of the deployed surfaces: connector and LLM-proxy
  liveness and version, the hosted accounts pages, the web chrome and its
  `/open` page, the redirects that send the web client and the sign-in pages
  each to the one host that serves them, the redirects off the legacy chrome
  hosts, the download redirect, and the release feed's channel manifests and
  installers.

**Target: `binary` and `backend` are fixtures.** Which artifact to test, and
which backend to test it against, are both fixtures, so a scenario is decoupled
from their selection and creation: `test_foo_1234(binary, backend)`. The
`binary` fixture resolves a published build from a release channel's feed
manifest, a local path, or the dev checkout's Electron; the `backend` fixture
resolves a tier's committed `client.toml` and `deploy.toml`, or an activated dev
env. In CI the target is **(alpha, production)** -- that pairing is the value the
suite adds. The channel and the tier are workflow inputs, so the target can vary
with the trigger later. Linux runs first, on `ubuntu-latest`, against the `.deb`
(an implementation detail, not a commitment); macOS is a fast follow.

**Trigger.** One: a deploy of the tier services to production, dispatched by a
successful `minds-admin env deploy` against production (`--skip-smoke` opts
out). A release-channel publish (`minds-release-channels.yml`) does not trigger
a run, so publishing a new app binary never starts one on its own. In CI the
run report, the manifest, the pytest log and the screenshots are uploaded as
the run's artifact, which `teardown` downloads. A daily run, when it is added, may carry a different
target (for example stable/production daily, alpha/production post deploy).
The release's staging rehearsal starts a run by hand from the release checkout
("Running it locally" below, and `apps/minds/docs/deploy/ops/services.md`,
*Which smoke run a deploy gets*); the workflow's Vault roles reach production
only, so staging has no CI run.

**Jobs.** Cleanup is the CI job's responsibility, segmented so the test job can
never delete resources and the cleanup happens regardless of what the test did:

- **`resolve`** fixes the channel and the tier once, so `setup`, `test` and
  `teardown` cannot drift onto different targets.
- **`setup`** mints the throwaway account, at an address in the test inbox, and hands it to
  the test job through a per-run Vault path.
- **`test`** holds only user credentials -- the persistent account and the
  throwaway account. It acts as a user, records every resource it creates in a
  run manifest, and never holds administrative or database credentials.
- **`teardown`** runs regardless: it releases any workspaces the run's accounts
  still hold, stopped ones included, turns off any shares left on, retires any
  workspace record the accounts still have active after that (one no pool lease
  backs, which a release would not reach), deletes every backup repository the
  accounts hold and removes their destroyed workspace records (a destroyed
  workspace's backup is kept thirty days and holds one of the plan's repository
  slots, so the persistent account would otherwise reach its cap and have every
  later create evict a backup first), deletes the throwaway account (through
  the connector's own `DELETE /account`, as its holder), deletes the per-run Vault
  path, and sweeps stale smoke resources from earlier runs by their
  `studio-smoke-` prefix.
- **`notify_slack`** runs regardless and posts the outcome. Its webhook is read
  from Vault; the channel is configured later, and the workflow keeps working
  when the webhook is not set.

**Accounts.** The persistent account signs in, creates, builds, shares, and
destroys; it is on the ally plan, the only plan with an LLM budget. A script and
a `just` recipe create it on a tier and put its credentials in the right Vault
path -- the operator runs that once per tier, as part of deploying this suite.
The throwaway account exists for the signup test and is deleted by `teardown`.
Both are minted through the connector's `POST /admin/test-signup`, which marks
them `is_smoke_test_account`, so the analytics lake leaves them out of product
metrics; the download probe's `download_events` row carries the suite's
User-Agent, which the analytics funnel leaves out as well.

**The test inbox.** Real email reaches the tests at the inbound address of the ci
tier's Postmark server ("Imbue Studio CI"), `<hash>@inbound.postmarkapp.com`.
Mail to `<hash>+<anything>` at that domain arrives there too, so each run takes an
address of its own by its suffix (`+studio-smoke-<run id>` here, `+ci-<random>` in
the deployment tests' `signup_email` fixture) and there is no mailbox to create or
delete. The server's API token reads the messages
(`apps/minds/imbue/minds/deployment_tests/signup_inbox.py`). It is a Sandbox server,
which delivers nothing it is asked to send, and no tier sends through it while ci's
`POSTMARK_ENABLED` is empty, so the token can neither mail anyone nor read a real
user's mail. Never give the tests another server's token.

| Who | Reads the token from |
|---|---|
| The deployment tests, and the smoke suite against a dev env | `minds/ci/postmark/POSTMARK_SERVER_TOKEN`; in CI, the copy the env build publishes with the run's secrets |
| The smoke suite against staging or production | `minds/<tier>/smoke/TEST_INBOX_SERVER_TOKEN`, a copy of it |

`TEST_INBOX_SERVER_TOKEN` in the environment comes before either. When the ci
server's token is rotated, write the new one to all three entries. The production
workflow's `setup` job may read no token, so it is given the inbox's address, in the
repository variable `TEST_INBOX_ADDRESS`. On staging and production the tier's own
Postmark server sends the mail this one receives, so the run shows that the email is
sent and that its link works, and not that another provider would accept it.

**Mutual exclusion and the single rerun.** Runs are rival and exclusive: no two
smoke invocations run at the same time (a GitHub `concurrency` group per tier,
queued rather than cancelled). The test step gets one rerun before the run counts
as failed, unless its only failures are default-workspace-template tests, which
fail the same way again (see below); `teardown` cleans up after both attempts.
The rerun launches a fresh install too, so it goes through the first run again,
and it fails before launching while the first attempt's workspace is still held
by the persistent account (see "How the journey drives the app"): it helps only
an attempt that failed before its create, or after its destroy.

**CI keys that talk to production.** This is the first CI workflow holding
production credentials. These are CI's keys, which happen to give one specific CI
job access to production; each one belongs to a named job of `minds-smoke.yml`:

| GitHub Environment | Vault role and policy | Reads | Writes |
|---|---|---|---|
| `minds-smoke-setup` | `ci_minds_smoke_setup_production_access` | `minds/production/supertokens/MINDS_ADMIN_KEY` | `minds/ci/smoke-runs/*` |
| `minds-smoke-test` | `ci_minds_smoke_test_production_access` | `minds/production/smoke/*`, `minds/ci/smoke-runs/*` | nothing |
| `minds-smoke-teardown` | `ci_minds_smoke_teardown_production_access` | `minds/production/supertokens/{MINDS_ADMIN_KEY,SUPERTOKENS_CONNECTION_URI,SUPERTOKENS_API_KEY}`, `minds/production/neon/DATABASE_URL`, `minds/production/smoke/*`, `minds/ci/smoke-runs/*` | deletes `minds/ci/smoke-runs/*` |

Paths are under the `secrets` mount. The persistent account lives at
`minds/<tier>/smoke/{SMOKE_ACCOUNT_EMAIL,SMOKE_ACCOUNT_PASSWORD}`, the per-run
handoff at `minds/ci/smoke-runs/<run_id>/`, and the Slack webhook at
`mngr/ci/SLACK_MINDS_SMOKE_WEBHOOK` (read through the existing `mngr_ci_gh`
role). The roles and policies are defined in the imbue-ai/vault terraform repo.

**How the journey drives the app.** The build under test is whatever the
channel serves, so it cannot carry an accommodation for being driven from a
test: the suite makes the app's process look like an installed one instead.
It is launched from an empty directory outside any checkout, on an
environment composed by the launcher rather than inherited -- every
`PYTEST_*` variable (pytest's own marker, which mngr's config guard reads,
and the resource guards' per-test switches, which make a guarded binary exit
127), every `MNGR_*` / `MINDS_*` variable of the test process, the `UV_*`
switches the mngr test harness sets (`UV_OFFLINE` would forbid the app's
first-launch `uv sync` the managed CPython it downloads), the test venv, and
the resource guards' shim directory on `PATH` are dropped, and
`STUDIO_ROOTS_OVERRIDE`, `MINDS_ROOT_NAME`, the client config and `DISPLAY` are set
explicitly. The `BROWSER` it is given is a no-op, so its web-login never
reaches the operator's own browser (which would hand whatever account is
signed in there to the app).

The journey goes through the app's first run the way a new user does, so it
needs a fresh install: the app has to open on its first-run sign-in page
(`#start-flow`), and any other landing fails the journey saying so. The first
run creates a workspace only for an account that has none, so before the app is
launched (and before a channel's build is downloaded) the suite asks the
connector, as the persistent account, for the workspaces it holds (`GET
/workspaces`, which lists stopped ones too), and fails naming their pool rows
if there are any. It then reads the account's workspace records (`GET
/sync/records`) and fails naming each active one by workspace id, display name
and provider. The app decides from the number of active records the sign-in
hand-off reports, and `GET /workspaces` lists pool leases only, so the record
of a workspace no lease backs (one created on someone's own machine while
signed in as the account) shows up in that second read alone. A record the
suite cannot read fails the check as well, since it may be an active one.
`just minds-smoke-teardown` clears both: it releases the leases, then retires
whatever records are still active, and then deletes the backups the destroyed
workspaces left. On the sign-in
page the suite unticks "Help improve Studio" (a test run is not a user's
install), presses Sign in, which records that answer, and completes the hosted
sign-in the modal offers in its own headless Chromium.

The app then creates the account's first workspace by itself and routes to its
creation page; the journey types no name and fills no form. It requires the
page's heading to be the welcome a first workspace gets, waits for the
workspace or the create's failure, and waits for the cover the app keeps over
the new workspace to lower itself onto the workspace's own provider page.
The workspace is created in the region the app picks for where this machine's
workspaces run; a run therefore fails when that region is out of pool capacity,
which is a true thing to report about the tier. A create that names no
workspace is named by the app, so the launcher sets
`MINDS_DEFAULT_WORKSPACE_NAME_BASE` in the app's environment to the run's
`studio-smoke-<run id>-<random>` name, and the journey requires the app's
listing to carry that name, under the persistent account. The app normalizes
the base it reads (lowercase, each run of other characters one dash) and
refuses to start on one longer than 59 characters, and the workspace gets the
normalized base whole. The launcher therefore sets, and the journey expects,
the name as the app reads it (the suite computes it with the app's own
reader), and a run id too long for the name, past 37 characters, fails the run
before the app is launched. The first run's
create also shares the workspace: the journey waits for the share to report
enabled and records it in the manifest then, and never presses the publish
switch itself.

A fresh workspace boots with no AI credentials, and its provider page covers
its desktop until its owner connects a provider and presses Next, or presses
Skip. A user gives it the account's own through the chooser a tile opens: its
"Sign in with Imbue" lane floats the desktop's AI-keys dialog, whose button
mints a LiteLLM key and shows a two-line credential blob to paste back into the
lane. The suite sends the requests behind that lane directly -- the dialog's
own two (`GET /ui/api/ai-keys` for the account the workspace's key is created
under, then the connector's `POST /keys/workspace-mint` through the desktop's
connector pass-through), then `POST /api/claude-auth/submit-credentials` from
the provider page's own frame,
requiring the workspace to report back the proxied `imbue` auth mode -- without
driving the lane's own controls; exercising those is a follow-up recorded in
the spec. It then requires the page to list that account under "Connected" and
presses Next, which takes the page down and starts the main chat's agent, idle
until it is sent something. The prompt is later typed into the desktop's
launcher field and sent with Enter, which sends a text to the workspace's main
chat (the chat app's `main` launch path): in a fresh workspace that is the
welcome chat, named "Main", open on the first conversation's ways to start.
The prompt is none of them, so the agent takes it as an ordinary request. The
suite reads the main chat's id from the chat app's own `GET /api/chats`
(`main_chat_id`) before pressing Enter, then waits for that chat's page to show
the prompt and the reply.

**An idle workspace's CPU.** Once the journey has connected its new
workspace's AI provider, and before the template's suites touch it, step 3a2
checks that the workspace costs little CPU when nobody uses it. It waits for
the workspace's first-boot `env-converge` to end, lets it settle for a minute,
then has a program in the workspace walk `/proc` twice two minutes apart. gVisor's `/proc/stat` reads as zero, so CPU is
the change in every process's own plus reaped-children time, the way the
template's resource sampler counts it; the program and the exec session that
started it are left out. The CPU in use, counted in cores so that the limit
means the same on a 4-core pool host as on a larger machine, must stay under
0.3 cores. A workspace on a 4-core staging pool host measured 0.23 cores in
December 2026, with its main chat's agent idle and a desktop connected; the
limit leaves room for that reading's drift, and
[#3748](https://github.com/imbue-ai/mngr-internal/issues/3748) is about
bringing the usage and then the limit down. The measurement and the busiest processes go to
`.test_output/smoke/<test name>/idle-cpu.md`, which the workflow adds to the
job's summary page, and into the failure text when it is over the limit. The
check against the limit is the `dwt:idle-cpu` subtest, so the run's verdict
counts its failure with the template's; the step's own failure (the workspace
could not be reached, never settled, or printed unreadable walks) is the step's
subtest.

**Stopping and starting the workspace.** Step 4b, after the agent's first
reply and before the share is visited: the workspace is shared from its create,
a stop takes its link down with the machine, and the share step waits for the
link to be live again. The journey opens the account's home page and presses
the workspace's Stop control, agreeing to the question it asks through a native
dialog, then its Start control, and then the row itself, which re-enters the
workspace:

- The app's own stop request returns once the connector has accepted the stop,
  and the row can read "Stopped" before the machine's disks have finished
  uploading. So the journey asks the connector, as the account, for the
  workspace's own status (`GET /workspaces/{id}`) and presses Start only once
  that reads `stopped`, which the connector reports when the upload is
  verified. After the start it requires the connector to report `running` and
  the app's listing to carry `host_state` `RUNNING`.

- A start that follows the stop at once restarts the machine in place, which
  is what a run does by default. The stop itself uploads the machine's disks,
  about 13 GB in about two minutes
  (`docs/deploy/reference/workspace-stop-start.md`).
  `MINDS_SMOKE_RESTORE_FROM_STORAGE=1` (the workflow's `restore_from_storage`
  input) has the journey wait until the machine has left its server, which the
  connector shows by clearing the row's address when the tier's retention
  window closes: ten minutes from the stop request on staging and production,
  so that run waits out the rest of the window. The start can then only restore
  the machine from object storage, onto any server in the region and at new
  ports, which is the half that proves the upload is usable and that the app
  moves its pinned host keys to the new endpoints. The journey reads the window
  from the tier's `deploy.toml` (`[storage] stop_retention_seconds`) and allows
  fifteen minutes past it. Any value but `1`, `0` or unset, or a tier that
  stamps no window, errors the journey before the app launches.

- The workspace has to be usable afterwards: its desktop renders again, a
  chat's page is framed again, `hello.py` still holds the run's nonce (read
  through the app's own mngr, before the stop and after the start), and the
  main chat answers a second prompt. A stop ends every process on the machine,
  so that prompt asks the agent to start the server from the unchanged file
  again, which the share step then serves.

The same controls are driven per PR against a local Docker workspace by
`test_workspace_stops_and_starts_from_the_home_page_via_electron` (1.2).

**Granting the workspace.** Step 5b, opt-in, after the share has served the
app and before sharing is turned off. The journey otherwise opens its own
share and turns it off, and admits nobody; the grant is there so that a run
recorded as a profile has one to measure. With
`MINDS_SMOKE_SHARE_GRANTEE_EMAIL=<address>` set, the journey opens the
workspace's Sharing page in Settings, adds the address to the whole workspace
from the page's add row, and waits for the grant's card to say what became of
the invitation the grant sends:

- Granting makes the tier email a real invitation to the address, so it has to
  be a mailbox the run owns, such as its throwaway account's
  (`MINDS_SMOKE_THROWAWAY_EMAIL` in the handoff file `just minds-smoke-setup`
  writes). The workspace belongs to the persistent account, whose own address
  the page refuses. CI's run after a deploy leaves the variable unset: the
  journey then grants nobody, and its report's step table lists step 5b as
  skipped.

- The page draws from a local read before the read that confirms the share
  with Imbue Cloud has answered, and its add row is live from that first draw.
  The journey waits for the page to settle, with the publish switch on and at
  rest, before it presses Add, so the grant is not saved alongside that read.

- The step is done when the card says where the invitation stands ("Invited
  just now", "Invite email failed: send the link to them yourself") or shows
  the sentence it was refused with. An invitation the tier refused, for the
  allowance or the cooldown, or could not send is an answer rather than a
  failure: the grant is saved by then. An entry the page will not take, or a
  grant it cannot save, fails the step with the page's own sentence.

- A profiled run (`MINDS_SMOKE_PROFILE_FILE`, below) then holds the grant in
  the backend's lane: `POST /ui/api/users/resolve`, the page's account lookup
  for the address; `PUT /api/v1/workspace-sharing/<workspace_id>/grants` with
  `sharing.save_grants` under it; and
  `POST /api/v1/workspace-sharing/<workspace_id>/invitations` with
  `sharing.invite` under it.

**The template's CI suites in the workspace.** default-workspace-template's CI
runs its three pytest roots (the repo root, `system/apps/chat` and
`system/apps/system_interface`) through offload, in Modal sandboxes built from
the workspace image. A real workspace runs them in a gVisor container on a pool
host, which differs in ways CI cannot see, and agents run the same suites there.
So once the journey's workspace is past its first run, before anything is asked
of its agent, step 3b runs those suites inside it:

- What runs is read from the workspace itself: each `offload-modal*.toml` at the
  template's repo root, at the version the workspace was created from, gives a
  suite's command, the arguments every run adds, its environment (including
  `DWT_REQUIRE_WORKSPACE_ENV=1`, under which a skipped test fails), and its test
  groups. Every group runs the way offload runs it: the group's failures rerun
  with pytest's `--lf` up to its `retry_count`, and a test that passes on any
  attempt passes.

- The suite reaches the workspace through the app's own mngr (`mngr exec` on the
  app's host dir under its data home, from its launch directory), so it needs no
  credential beyond the app's sign-in. It starts a runner detached under
  `/var/tmp/studio-smoke-dwt/<run id>/`, which first waits for the workspace's
  first-boot `env-converge` (it installs the browser stack the browser tests
  need), then polls it and fetches what it left into
  `.test_output/smoke/<test name>/dwt/`: each attempt's junit report and log,
  the configs it read, and `summary.md`.

- The suites run one after another, where CI spreads them over twenty sandboxes,
  so they get 75 minutes, less however long step 3a2 took (its first-boot wait
  included); past that the runner is stopped and every unfinished group is
  reported as such. The journey's timeout, one session's
  `PYTEST_MAX_DURATION_SECONDS` and the CI job's timeout all grow to fit.

- The template under test is the one the build under test pins: the first
  run's create is made from the build's `FALLBACK_BRANCH`, so a
  channel's published build exercises that channel's tag and a checkout
  exercises its own. The journey reads the leased pool row's
  `repo_branch_or_tag` from the connector's lease listing, logs it at Step 3
  (`pool row <id> baked at template <tag>`), and writes it at the top of
  `summary.md`. A row's tag is the template the suites ran against only on the
  fast path: a slow-path create leases a row baked at another tag and rebuilds
  its container. `MINDS_SMOKE_EXPECTED_TEMPLATE_REF=minds-v<version>` makes
  Step 3 fail unless the row was baked at that tag, for a run meant to certify
  a release's template; unset, nothing is checked.

Every template test is reported as a subtest of the journey labelled
`dwt:<suite>::<node id>`, so each one that fails in the workspace is its own
`SUBFAILED` result carrying its failure text, and the journey carries on. A run
that went wrong rather than its tests (a group that crashed, never ran, or wrote
no report) is reported as `dwt:<suite>::[<group> group]`. The step's own
failure, when the configs cannot be read, the runner cannot start, or its
results cannot be fetched, fails the `Step 3b` subtest instead, which counts as
a journey failure. Each session writes `.test_output/smoke/verdict.json`,
counting failed template tests apart from every other failure: the workflow
skips its rerun when those are the only failures, and adds each `summary.md` to
the job's summary page.

`MINDS_SMOKE_SKIP_DWT_TESTS=1` skips steps 3a2, 3b and 3c (the OOM drill,
below): the journey reports each as a `SUBSKIPPED` subtest and goes on. Unset or
`0` runs them, and any other value errors the journey before the app launches.
A dispatch of the workflow sets it through the `skip_dwt_tests` input, where
`true` skips and the default is
`false`. The dispatch `minds-admin env deploy` starts after a production deploy
passes `skip_dwt_tests=true`: a services deploy changes neither the template
nor the pool hosts, which is what these tests exercise. These tests run in
exactly one situation, a new desktop release deployed to staging, and every other
run sets the variable to `1` explicitly, the hand dispatch after a channel publish
included (`docs/deploy/ops/services.md`, *Which smoke run a deploy gets*). That
staging run is made from the checkout at the release commit with
`MINDS_SMOKE_EXPECTED_TEMPLATE_REF` set to the release tag
(`docs/deploy/ops/app-release.md`, *Reading the rehearsal's smoke run*): it is
where a new template tag meets its own CI tests in a real workspace, and the
release rule is that nothing of the release is deployed, baked or promoted on
production until it has passed.

**The template's OOM drill in the workspace.** Under memory pressure a
workspace's earlyoom sheds processes in the order the template's shed policy
sets (`system/services/oom_priority/src/oom_priority/bands.py`). The template's
drill, `system/services/oom_priority/bin/oom_drill.py`, checks that order
against the real earlyoom: it starts one memory-holding sleeper at each score
the policy assigns, from an aged chat (1000) down to a user agent (300), grows
memory until earlyoom has shed them all, and checks each kill against a
prediction of earlyoom's own choice. Its unit tests in the template hold its
scores to the policy, so a policy change that does not move the drill fails the
template's CI. Step 3c, right after step 3b, runs the drill the workspace holds
in a gVisor container on a pool host, which no CI run of the template does:

- It runs the way step 3b's runner does, detached under
  `/var/tmp/studio-smoke-oom-drill/<run id>/` through the app's own mngr, and
  is polled; it needs no preparation, since the drill stops the Screen's desktop
  itself. The main chat's agent is up by then, started when the provider page
  was left, and has been sent nothing. The drill gives up after
  six minutes and the step after seven.
- Its result is one template test, `dwt:oom-drill::system/services/oom_priority/bin/oom_drill.py`:
  a failed drill is a `SUBFAILED` result carrying the drill's reason, the order
  it shed the sleepers in and how it judged each kill, and, like any failed
  template test, it skips the workflow's rerun. Its verdict, its log and its
  runner's files land in `.test_output/smoke/<test name>/oom-drill/`, beside the
  `summary.md` the workflow adds to the job's summary page.
- The step's own failure, when the drill cannot be started or its verdict
  fetched, fails the `Step 3c` subtest instead.
- It runs only where step 3b does, so the automated run after a production
  deploy does not drill. Whether it should is undecided; making it drill is a
  small change, since step 3c would only have to stop following
  `MINDS_SMOKE_SKIP_DWT_TESTS` (`specs/minds-smoke-tests/spec.md`, "Later").

The same drill runs from a laptop, against any template checkout, with
`just dwt-oom-drill [template_dir]`: a throwaway local Docker workspace built
from the checkout, drilled and destroyed. That workspace runs under runc, not
gVisor, so it is the check for a policy change before it lands, and this step
is the one in the production runtime.

**Running it locally.** The suite also runs from a developer laptop against
staging or production with nothing but this checkout, so a developer can see
whether the tier passes or fails without a CI run. On staging the build under
test is this checkout (`MINDS_SMOKE_DEV_CHECKOUT=1`): a published build is
baked for production, and the suite refuses to point one at another tier. What
a run needs:

- Vault: `vault login -method=oidc role=minds_staging` for staging; production
  needs the production role. The suite reads the persistent account from
  `secrets/minds/<tier>/smoke/{SMOKE_ACCOUNT_EMAIL,SMOKE_ACCOUNT_PASSWORD}` (or
  from `MINDS_SMOKE_ACCOUNT_EMAIL` / `MINDS_SMOKE_ACCOUNT_PASSWORD`), and the
  test inbox's token from `TEST_INBOX_SERVER_TOKEN` beside them;
  `minds-smoke-create-persistent-account` and `minds-smoke-setup` read
  `secrets/minds/<tier>/supertokens/MINDS_ADMIN_KEY` (or `MINDS_ADMIN_KEY`);
  `minds-smoke-teardown` also reads
  `secrets/minds/<tier>/supertokens/{SUPERTOKENS_CONNECTION_URI,SUPERTOKENS_API_KEY}`
  and `secrets/minds/<tier>/neon/DATABASE_URL`, which the stale sweep needs to
  list the tier's accounts and find the pool rows an abandoned one still holds.
  Deleting an account needs no store credentials of its own: the connector's
  two deletion steps do the removal, so the throwaway goes through
  `DELETE /account` as its holder and only ending a grace period early is an
  operator call.
- Toolchain: `uv run playwright install chromium` once (the hosted sign-in page
  and the share visit run in the suite's own headless Chromium). For the
  dev-checkout build, the Node `apps/minds/.nvmrc` pins and its pnpm on `PATH`
  (installed as `apps/minds/docs/dev-setup.md` describes; from the repo root,
  `export PATH="$HOME/.nvm/versions/node/v$(cat apps/minds/.nvmrc)/bin:$PATH"`), then
  `cd apps/minds && pnpm install --frozen-lockfile && node scripts/ensure-binaries.js && node scripts/ensure-doorway.js && pnpm run build:ui`.
- A profile of the run, when `MINDS_SMOKE_PROFILE_FILE=<absolute path>` is set: the
  app under test is launched with `MINDS_PROFILE_FILE` at that path, so the backend,
  its `mngr` processes and the page record the whole journey as one Perfetto trace
  (`apps/minds/docs/dev-setup.md`, "Profiling a session"). Keep the path outside the
  run's data home; the file is complete once the app has quit.
- A grant, when `MINDS_SMOKE_SHARE_GRANTEE_EMAIL=<address>` is set: the journey
  grants its workspace to that address, which the tier then emails a real
  invitation, so name a mailbox the run owns ("Granting the workspace" above).
  Unset, the journey grants nobody.
- The build under test, named by one env var: `MINDS_SMOKE_DEV_CHECKOUT=1` runs
  this checkout's Electron (the laptop default, and the only mode exercised so
  far); `MINDS_SMOKE_BINARY_PATH` names an installed executable (untried on
  macOS, where an installed Imbue Studio.app holds a single-instance lock, so
  quit the running app first, and where a packaged build starts only from inside
  a folder named `Applications`); `MINDS_SMOKE_CHANNEL=alpha` downloads and unpacks
  the channel's published build: the Linux `.deb` on Linux x86_64 (what CI runs;
  needs `dpkg`), or the Apple Silicon `.zip` on an arm64 Mac (unpacked with
  `ditto`; the only Mac build the feed publishes).

The sequence, with `<tier>` staging or production and `<run-id>` lowercase
`YYYYMMDDtHHMMSSz`:

```bash
just minds-smoke-create-persistent-account <tier>                     # once per tier; writes the account's Vault leaves
just minds-smoke-setup <tier> <run-id> /tmp/smoke-<run-id>.json       # the throwaway account the signup test verifies
export MINDS_SMOKE_HANDOFF_FILE=/tmp/smoke-<run-id>.json
MINDS_SMOKE_DEV_CHECKOUT=1 just minds-smoke <tier>                    # -k journey, -k signup or -k probes narrows it
just minds-smoke-teardown <tier> <run-id> --state /tmp/smoke-<run-id>.json
```

A run needs the persistent account to hold no workspace when it starts: no
pool lease and no active workspace record (the journey fails before launching
otherwise, naming the pool rows or the records; `just minds-smoke-teardown`
releases the former and retires the latter). It leases one pool row in the region the
app picks for this machine:
one baked at the build's template tag when the pool has one available there,
else any row there, whose container the create rebuilds at the tag (the slow
path; `MINDS_SMOKE_EXPECTED_TEMPLATE_REF=minds-v<version>` fails the journey
in that case, for a run meant to certify a release's template). A pool with no
row to lease there at all fails the run, which is a true thing to report about
the tier. The run then mints one LiteLLM key
for the persistent account, runs default-workspace-template's CI suites and its
OOM drill in the workspace (up to 75 and 7 minutes; `MINDS_SMOKE_SKIP_DWT_TESTS=1`
skips both, which every run except a new desktop release on staging should), and
has a real agent build the hello-world app, and stops and starts the workspace
(`MINDS_SMOKE_RESTORE_FROM_STORAGE=1` waits out the retention window first, so
the start restores it from object storage); a
passing journey destroys its workspace and turns its share off itself. After a
failed run, `just minds-smoke-teardown` releases whatever the manifest and the
two accounts still hold, turns off their shares, retires the workspace records
they still have active, deletes the backups their destroyed workspaces left,
deletes the throwaway account,
and sweeps `studio-smoke-` accounts older than a day. A fixture
whose input is missing skips and names the input, but a run that names a handoff
which is not there fails, since its setup did not finish. Screenshots land under
`.test_output/smoke/<test name>/`, and the run manifest at
`.test_output/smoke/run-manifest-<run id>.jsonl` (the run id from
`MINDS_SMOKE_RUN_ID`, else the handoff file, else minted when the session
starts) unless `MINDS_SMOKE_MANIFEST_PATH` names a place;
`just minds-smoke-teardown` reads that file by default. Helpers
live in `apps/minds/imbue/minds/smoke_tests/`; the tooling is
`apps/minds_admin/scripts/smoke_tests.py` (`setup`, `teardown`,
`create-persistent-account`), each with its own `just` recipe.

**Against a dev env.** The same recipes take a deployed dev env's name in place
of the tier (`just minds-smoke dev-<you>`), with the dev tier's Vault token
(`vault login -method=oidc`, the default role's login, which reads the dev
tier) and the dev-checkout build. What differs from a tier:

- Accounts. A dev env's accounts are its own, in a SuperTokens app of its own,
  while `secrets/minds/dev/smoke` is one Vault entry for every env of the tier.
  `just minds-smoke-create-persistent-account dev-<you>` therefore keeps the
  env's persistent account in `smoke_account.json` (owner-readable only) beside
  the env's `client.toml` under its state root, and the suite and
  `minds-smoke-teardown` read it there. The admin key is still the tier's
  (`secrets/minds/dev/supertokens/MINDS_ADMIN_KEY`). The stale sweep reads the
  env's SuperTokens app and pool database from the env's own `secrets.toml`:
  the tier's Vault entries name the core's default app and the box registry.
- The template. A dev env's pool is baked from a template checkout
  (`just pool-bake-from-worktree`) and stamped with that checkout's branch, so
  it holds no row at the release tag the build pins, and the journey's create
  would take the slow path and rebuild a row at that tag.
  `MINDS_SMOKE_TEMPLATE_DIR=<absolute path of the checkout>` launches the app
  the way `just minds-start-pool` does: its creates ask for the checkout's
  `origin` remote at its current branch, which leases a baked row on the fast
  path, and the first run's own create still goes to Imbue Cloud.
- The probes. A dev env declares no `[origins]` block and publishes no release
  feed, so the legacy-hosts probe, the one-host redirect probe and the ten
  feed probes skip, and the web chrome probe runs against the connector's own
  host, which serves the chrome there.
- The display. On a Linux desktop the app opens its window on `DISPLAY`; run
  the recipe under `env -u DISPLAY` to have the suite start an Xvfb of its own.

```bash
just minds-smoke-create-persistent-account dev-<you>                  # once per env; writes smoke_account.json under its state root
just minds-smoke-setup dev-<you> <run-id> /tmp/smoke-<run-id>.json
export MINDS_SMOKE_HANDOFF_FILE=/tmp/smoke-<run-id>.json
MINDS_SMOKE_DEV_CHECKOUT=1 MINDS_SMOKE_SKIP_DWT_TESTS=1 MINDS_SMOKE_RUN_ID=<run-id> \
  MINDS_SMOKE_TEMPLATE_DIR="$PWD/.external_worktrees/default-workspace-template" \
  just minds-smoke dev-<you>
just minds-smoke-teardown dev-<you> <run-id> --state /tmp/smoke-<run-id>.json
```

**The run report.** Every session writes `.test_output/smoke/report.html`
beside `verdict.json` and names it at the end of its output; a collect-only
session writes none, so it never replaces the last real run's report. The
report is the run one level below its verdict. Its header gives the verdict
and links each failed scenario. The run section says when the session ran and
for how long, where (the GitHub Actions run, or the machine), from which commit
(and whether the checkout was dirty, or the commit unpushed so its links do not
resolve yet), the pytest command and selection, the tier's URLs, and the build
under test. The parameters table lists the suite's inputs the environment set,
each with its value and what it does; the rest fold away. Every selected
scenario follows, grouped by outcome in folds of their own, failures first and
open, passes and skips closed: its duration by phase, why it failed or
skipped, the subtests it reported (each failed `dwt:` test with its failure
text), its screenshots and the other files it wrote during this run, and a
link to its source at the run's commit. The journey records each of its steps
in `.test_output/smoke/<test name>/steps.jsonl` (`steps.py` among the helpers),
so its scenario shows which steps completed, how long each took, and the step
it did not finish. A scenario that launched the app links that app's Sentry
issues: a fresh data home mints a fresh install id, Sentry's `user.id`, so the
search finds exactly the errors this run's app reported, in the tier's Python
and JavaScript projects. The link needs the Sentry organization slug in
`SENTRY_ORG` (a repository variable in CI), which the repo does not hold;
without it the report names the install id to search for. In CI the job
summary links the artifact that holds the report, and before a rerun the first
attempt's output, its report included, is kept under `attempt-1/`.

**Prerequisites before the first production run.** The Vault terraform change is
applied and the three GitHub Environments exist; the operator has run the
persistent-account script against production; the Slack webhook secret exists
(optional -- the workflow runs without it).

### 1.11 Files: the file types it shows, and adding one

Files is the app inside every workspace that files are opened in. It is built in default-workspace-template, under
`system/apps/files/`, whose README says how it draws each kind of file. The file types a user can view or play
there are specified in `apps/minds/behaviors/files/`: a feature per broad kind (documents, pictures, audio and video),
and in it a scenario per type, each with a coordinate of its own (`files.view-pdf`, `files.view-png`, ...) and each
saying only what Files does for the type it names.

`apps/minds/test_files_e2e.py` witnesses them with one test on one workspace, created through the real desktop app.
For each type it writes a sample into the workspace's container, opens the file's view page in a Files window with
`workspace-layout open files --path <file>?view`, and waits until the page shows the content, not merely loads:

- a PDF: its first page inked, and that page's text in its text layer;
- Markdown: the heading drawn as a heading, and the bold words in bold;
- plain text: the text in the editor the view page only reads;
- a picture: the page's image decoded, so it has a width;
- a recording or a video: the page's player has read the file, knowing its length or its size, with no media error.

Each type is a subtest named for its coordinate. A document has a function of its own (`_view_a_pdf`,
`_view_a_markdown_file`, `_view_a_plain_text_file`) holding its sample and its check. Pictures, recordings and videos
have one function per kind (`_view_a_picture`, `_play_a_recording`, `_play_a_video`), given a sample file from
`test_only_assets/files_e2e/` at the repository root, whose README says how each was made. The samples sit there, not
beside the test, because nothing under `test_only_assets/` ships: the desktop app packs everything under `apps/minds/`,
and the public mirror that workspace images install mngr from exports it. Writing the file and opening and closing its
window are shared. The test carries `release_e2e_run`, so no pull request's CI runs it: it runs on
`run_minds_release_tests` dispatches, in the snapshot stage (1.6). The guard
`imbue/minds/test_behavior_corpus.py::test_every_files_behavior_is_witnessed` runs with the unit tests and fails
while a scenario under `files/` has no test carrying `@pytest.mark.witnesses(<its coordinate>)`.

To add a file type:

1. Add a scenario to the feature of its kind, tagged `@view-<type>`. Its Given and When repeat its neighbours' with
   the new type and file name, and its Then says what the view page shows. Say what Files does for the type and nothing
   about what it does not: a limit is a behavior of its own, which only someone with the authority to set it adds.
   `uv run mngr behaviors validate --root apps/minds/behaviors` checks the language.
2. The guard now fails, naming the new coordinate.
3. In `test_files_e2e.py`, add a subtest named for the coordinate, and the coordinate's `@pytest.mark.witnesses`
   marker to the test. For a picture, a recording or a video, the subtest calls the function of its kind with a sample
   added to `test_only_assets/files_e2e/`. For another kind, add a function beside `_view_a_pdf` that writes a sample and
   waits for something true only once its content is shown. The guard passes.
4. Run the test (below). If it passes, Files already draws the type.
5. If it fails, its message says what the page showed instead. Build the viewer in Files as a paired
   default-workspace-template change (`apps/minds/docs/dwt-mngr-pin.md`), and run the test against that branch.

To run the test:

- Locally on Linux, `just minds-test-electron-files`, with Docker running and `apps/minds/node_modules` installed
  (`just minds-install`). Like the other Electron recipes, it first materializes the paired template worktree at
  `.external_worktrees/default-workspace-template` unless one is already there.
- In the snapshot sandbox, with Modal credentials: mint an image, then run the test from it.

  ```bash
  uv run python scripts/snapshot_minds_e2e_state.py
  MINDS_RELEASE_E2E=1 MINDS_SNAPSHOT_TEST_FILTER=test_files_shows_a_file_of_each_type_its_behaviors_name \
    just test-offload-minds-snapshot <image-id>
  ```

## Part 2 -- End-to-end tests worth adding

Legend for where each test best fits:

- **[snapshot]** -- fits the modal-snapshot stage (a live, stopped DEFAULT_WORKSPACE_TEMPLATE workspace
  already in Docker); add to `test_snapshot_resume.py`-style files with marks
  `minds_snapshot_resume` + `docker`. These fan out in parallel in offload and
  need no imbue_cloud login.
- **[electron]** -- needs the real Electron app driver. These now run in the
  modal-snapshot stage too (mark `minds_snapshot_resume`), reusing the snapshot
  image's baked Electron/Playwright/Xvfb toolchain; request the `xvfb_display`
  fixture so the test gets a display in the offload sandbox. See
  `test_create_workspace_and_sign_in_via_modal_then_chat_via_electron`.
- **[local]** -- a plain integration test (Flask test client or pure logic), no
  Docker; runs in the default offload suite.

All of these avoid imbue_cloud sign-in. Anything that needs a *remote* host
(Modal/AWS/Vultr) or a logged-in account is explicitly called out as
release/deployment-only and is **not** recommended for the snapshot stage.

### 2.1 Against the modal snapshot (highest leverage -- parallel, no login)

The snapshot already has a running-then-stopped DEFAULT_WORKSPACE_TEMPLATE workspace with `mngr` and a
resumable container. That makes it the cheapest place to assert real
cross-component behavior.

1. **`/api/v1/workspaces` read API against a real workspace** [snapshot] --
   resume, hit `GET /api/v1/workspaces`, assert the resumed workspace appears
   with the expected `agent_id`/`name`/`host_state`; `GET
   /workspaces/<id>` returns matching detail; `GET /workspaces/<id>/version`
   returns the `original_minds_version` label. Today these routes are only
   unit-tested with stubbed resolvers.
2. **SSH grant injection + pruning round-trip** [snapshot] -- treat the resumed
   workspace as the target. `POST /api/v1/workspaces/<id>/ssh` now returns a
   brokered `127.0.0.1:<port>` loopback endpoint (local target); assert the
   tagged `minds-ssh-grant` line lands in the target's `~/.ssh/authorized_keys`
   (via `mngr exec cat`), then re-request and confirm the same-requester line is
   refreshed (not duplicated) and any expired line is pruned. Real-world cover
   for the `compose_pruned_authorized_keys` wiring (unit-tested, but never
   exercised end-to-end over `mngr exec`).

2b. **SSH local->local broker connect** [snapshot] -- with two local workspaces
   in the snapshot (or the resumed one acting as both caller and target), call
   the `/ssh` route and then actually open an `ssh` session to the returned
   `127.0.0.1:<port>` using a keypair whose public half was submitted. Asserts
   the `SSHTunnelManager` reverse tunnel actually carries a connection to the
   target's sshd. No imbue_cloud needed -- the highest-value cover for the new
   broker.
3. **Workspace lifecycle stop/start** [snapshot] -- already added, through the
   home page's controls rather than the routes they call:
   `test_workspace_stops_and_starts_from_the_home_page_via_electron` (1.2)
   against a fresh local Docker workspace, and the smoke journey's step 4b
   (1.10) against an Imbue Cloud one. Extend with `POST /workspaces/<id>/stop`
   and `/start` called with a bearer token, the way an agent in another
   workspace calls them, asserting the `host_state` each answers with.
4. **Service discovery contract** [snapshot] -- assert the workspace writes
   `events/services/events.jsonl` with at least `system_interface` (and `web`,
   `terminal`), and that `mngr event <id> services/events.jsonl` returns them --
   the contract the desktop client relies on for byte-forwarding.
5. **Backup listing for an online workspace** [snapshot] -- if a restic repo is
   configured in the snapshot, `GET /workspaces/<id>/backups` lists snapshots and
   `is_backing_up` is a bool; otherwise assert the unconfigured shape (200 with
   an empty snapshot list and `is_configured` false). (Per-snapshot *export* is
   heavier; keep it [local] with a seeded restic repo via
   `restic_backup_a_file`.)
6. **Cross-workspace notification route** [snapshot] -- `POST
   /api/v1/agents/<id>/notifications` for the resumed workspace returns `ok` and
   lands an agent-message entry for that workspace in the notification feed.

### 2.2 Electron-driven (one more real lifecycle)

7. **Create -> v1 destroy round-trip** [electron] -- extend the existing create
   e2e: after `system_interface` renders, drive `POST
   /api/v1/workspaces/<id>/destroy`, poll `GET
   /workspaces/operations/destroy/<id>` to DONE, and assert the host is gone.
   Today only `scripts/launch_to_msg_e2e.py` (the self-hosted Mac job) and the
   smoke journey (1.10) drive the settings-page destroy through the app, and
   neither runs per PR; this would crystallize the destroy half as a CI-run
   acceptance test.

7b. **A second chat and a terminal from the launcher** [electron] -- from the
   ready workspace, press the launcher's `chat:new` row and wait for the new
   chat's composer, then its `terminal:new` row and wait for the terminal
   iframe (`NEW_CHAT_ROW_SELECTOR`, `NEW_TERMINAL_ROW_SELECTOR` and
   `TERMINAL_IFRAME_SELECTOR` in `e2e_workspace_runner.py` name them). No suite
   drives either row today; tracked as MIND-639 (second chat) and MIND-638
   (terminal).

### 2.3 Local integration (no Docker, no login)

8. **`require_api_or_cookie_auth` matrix** [local] -- table-driven: bearer-only,
    cookie-only, both, neither, wrong bearer -> assert 200 vs 401 across a
    representative route. Locks the dual-auth contract the whole `/api/v1`
    surface depends on.
9. **Operation-status routing precedence** [local] -- a workspace id that has
    both a stale restart record and a live destroy record resolves to the
    destroy (the documented precedence in `_handle_operation_status`); the
    `creation-` prefix routes to the creator.
10. **SSH grant validation 400s** [local] -- via the Flask test client with a
    stubbed `mngr` exec: empty/multi-line public key, whitespace in
    `requester_workspace_id`, missing `requester_workspace_id` -> 400 with the
    right message. (Requires making the route's `mngr exec` injectable; see the
    note below.)
11. **`compose_pruned_authorized_keys` over realistic files** [local] -- already
    added in `workspace_ssh_test.py`; extend with a fuzz-style case mixing user
    keys, comments, blank lines, and multiple grants to lock the
    preserve-verbatim guarantee.

### 2.4 Remote / account-bound (NOT for the snapshot stage)

These need a remote host and/or a logged-in account, so they belong in
release/deployment suites, not the snapshot stage. The release tier now has
real remote-workspace capacity (standing CI bare-metal boxes + a per-run
slice pre-bake stage -- `specs/remote-workspaces-in-ci.md`), which is where
the pool lease/create/stop-start tests run; the entries below are the
remaining ideas:

12. **SSH remote->remote establish + connect** [release] -- create two remote
    workspaces, grant SSH from one to the other, and actually `ssh`/`git pull`
    across. Exercises the implemented remote-direct path.
13. **SSH remote->local broker** [release] -- create one remote + one local
    workspace, grant SSH from the remote caller to the local target, and connect
    through the hub-brokered loopback endpoint. The broker itself is implemented;
    the local->local half can run in the snapshot stage (proposal 2b above),
    while the remote-caller half needs a cloud host so it stays release-only.
14. **imbue_cloud create + backup parity** [deployment] -- already covered
    in spirit by the `minds_deployment`/`minds_services` suites.

## Note on testability gaps

- The `/api/v1/workspaces/<id>/ssh` route shells out via `mngr exec` (through
  `_run_mngr_blocking`), which is not injectable, so success-path and 400/502
  cases can only be unit-tested after the exec call is made injectable (e.g. a
  callable on `state`). Proposals 2 and 10 depend on that small refactor; the
  pure key-composition logic is already fully unit-tested.
- The SSH **remote->local broker** (handoff #5) is implemented: a local
  Docker/Lima target's sshd is published on the hub's `127.0.0.1:<port>` (its
  host uses an SSH connector, so discovery *does* carry its endpoint), and the
  hub reverse-tunnels that into the caller's container via `SSHTunnelManager`.
  The decision logic is unit-tested (`workspace_ssh_tunnel_test.py`); the tunnel
  I/O needs a live caller+target, so its end-to-end cover belongs in the
  snapshot stage (local->local, proposal 2b) -- the remote-caller half still
  needs a cloud host and stays release-only.
