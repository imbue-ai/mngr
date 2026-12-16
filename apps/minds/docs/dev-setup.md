# Setting up Imbue Studio for development

This is the one-time setup for hacking on the Imbue Studio desktop client and its
stack from source. Run from source, the app targets production by default:
it reads the in-repo production `client.toml`, owns the production tier's data
roots, and needs nothing exported.

## Linux: one script

```bash
curl -fsSL https://raw.githubusercontent.com/imbue-ai/mngr/main/apps/minds/scripts/install-linux.sh | bash
```

That clones the repo to `~/mngr` (on `main`; `--version latest` picks the
newest `minds-v*` tag, `--version <ref>` any ref, `--install-dir` another
location) and installs everything below, then launches the app. From an
existing checkout, run it in place and it uses that checkout instead:

```bash
apps/minds/scripts/install-linux.sh
```

It is idempotent (re-run it after pulling to re-sync the venv and
`node_modules`, which it does on every run without asking). The toolchain
under `$HOME` (uv, nvm, the pinned Node and pnpm) installs after one
confirmation, and a fresh clone asks before it lands; anything that needs
sudo (apt packages, Docker CE, docker group membership, the AppArmor profile
described below) shows its exact command and asks first. `--yes` runs every step unprompted;
`--non-interactive` never prompts and instead prints the command for any
privileged step still needed. `--skip-docker` and `--no-launch` do what
they say. It writes `~/.local/bin/studio-desktop`, which starts the app from
the checkout.

The same script covers WSL2 ([wsl.md](./wsl.md), detected automatically)
and, with `--raspberry-pi`, a Raspberry Pi 5 always-on host
([raspberry-pi.md](./raspberry-pi.md)).

**Chromium's sandbox.** Ubuntu 24.04 and later deny unprivileged user
namespaces to a program with no AppArmor profile that allows them, and
Electron aborts as it starts when it can make none ("The SUID sandbox helper
binary was found, but is not configured correctly"). On such a system the
script installs a profile for the checkout's own Electron,
`/etc/apparmor.d/imbue-studio-source-<checkout>`, which confines nothing and
only allows those namespaces, as the packaged `.deb` does for its executable.
The profile names the checkout's path, so a checkout that is moved, or a
second one, needs the script run again. `apps/minds/scripts/start-desktop.sh`
checks before every launch and, where Electron could sandbox nothing, stops
with the one command that installs the profile; the app is never started with
its sandbox off.

## Testing Linux behaviour from a Mac

[linux-on-mac.md](./linux-on-mac.md) brings the real Linux app up in a Lima VM
over VNC, which is what you need for anything the path resolver, the data
migration or the Electron shell does differently there.

## macOS: prerequisites (install once)

- [ ] **uv 0.13.4 or later, git** -- the monorepo's core tooling. Every
      command is run via `uv run ...` from the repo root, and the root
      `pyproject.toml`'s `required-version` refuses an older uv.

- [ ] **Docker Desktop** (or colima / lima) -- local Imbue Studio agents run in
      Docker (or Lima) containers; start it before creating an agent.

- [ ] **Node 24.22.1 (via nvm) + pnpm 10.33.4** -- the Electron desktop
      client. Both versions are pinned (`apps/minds/.nvmrc`,
      `apps/minds/package.json` `engines`, `engine-strict=true`), so
      `pnpm install` refuses any other version. `nvm install` reads the
      `.nvmrc`; then `npm install --global pnpm@10.33.4` into that Node.

Then, from any directory:

```bash
apps/minds/scripts/start-desktop.sh
```

It selects the pinned Node, checks for the pinned pnpm (erroring with the
install command if either is missing), installs the Electron dependencies,
and runs `pnpm start`, which provisions the bundled binaries (git, restic,
lima, desync, the latchkey curl, unison and its file watcher) into a per-user
cache, builds the doorway (see [Trying the doorway](#trying-the-doorway)), builds the UI, and
launches Electron. The Linux launcher and the internal `just minds-start`
recipes end in this same script. You create your first agent in the app's
window, which opens already signed in.

## Brand fonts

Imbue Studio's pages are set in Imbue's brand fonts: ABC Diatype, ABC Diatype
Mono, ABC Diatype Semi-Mono, and Caslon Ionic for the first run's headline and titles. They are licensed, so no
font file is checked in. Building the front end (`pnpm run build`, `build:web`
and `dev` in `apps/minds/frontend`) first runs `scripts/fetch-fonts.mjs`, which
downloads the files it lacks from `https://imbue.com/fonts/` into `src/fonts/`,
checks each against a pinned sha256, and writes their `@font-face` rules to
`src/fonts.css`; both are gitignored. A file already there is not fetched
again, so only a checkout's first build needs imbue.com.

A build fails when a font cannot be fetched, so a packaged app and a deployed
web build never ship in the wrong type. With `STUDIO_FONTS_OPTIONAL=1` the
build warns instead and the pages fall back to the system's fonts. A launch
from source sets it (`pnpm start`'s `build:ui`, so `just minds-start` and the
Linux launcher too). The table of faces and their hashes is
`scripts/brand-fonts.mjs`.

## Profiling a session

Imbue Studio has an opt-in profiling mode that records a session as one trace
file the [Perfetto UI](https://ui.perfetto.dev) opens as is: the page's spans,
the backend's request and sharing spans, each warm `mngr` process's import,
wait and command, and, under Electron, Chromium's own trace of the shell and
the renderer, all on one timeline. It is off unless the backend is started
with a path to write to, and the path must not be under the logs directory a
bug report uploads (the backend refuses one). To measure a share-panel
operation from source:

1. Start the app with the trace file named: `MINDS_PROFILE_FILE=~/profiles/share-1.json just minds-start`
   (the shell's `--profile` launch argument does the same; see
   [desktop-app.md](./desktop-app.md#environment-variables)), or run the
   backend alone with `uv run minds run --profile ~/profiles/share-1.json`
   and open it in a browser, which records everything but Chromium's trace.
2. Open the share panel, publish, add a grant, close the panel. The page
   posts its spans as they happen, and each warm process hands its spans
   back as it finishes.
3. Quit the app. Under Electron the shell flushes Chromium's trace into the
   file and then stops the backend, which closes the file. Open
   `~/profiles/share-1.json` in the Perfetto UI, or serve it to the UI from
   localhost with Perfetto's own `open_trace_in_ui` script (fetched from
   `get.perfetto.dev`).
4. In the UI, the backend process shows one slice per request with the
   sharing spans nested under it; each `mngr_caller.call` slice has an arrow
   to the child process's lane, where the import, the wait, and the command
   are three slices; the `Imbue Studio UI` process shows the panel's
   operations with arrows to the requests that served them; Chromium's
   browser and renderer processes show what the page and the shell were
   doing meanwhile. A connector call's server-side duration is one
   OpenObserve query on the `trace_id` its slice carries.

For a function-level view of the backend, start it under viztracer instead
(`uv run viztracer --min_duration 500 --ignore_frozen -o ~/profiles/share-1.viztracer.json -m imbue.minds.main run --profile ~/profiles/share-1.json`),
then combine the two files (`viztracer --combine ours.json theirs.json -o combined.json`,
or `jq -s add`); both are on the system monotonic clock, so they line up
without rebasing. viztracer's filters are tuned per investigation:
`--min_duration` keeps the file small and `--include_files` narrows it to our
packages.

## Trying the doorway

The doorway (`libs/doorway`) takes the place of the latchkey gateway, behind two switches.
Both are on by default on every env (`is_doorway_offered` and `is_doorway_on_by_default` in its `client.toml`, which `minds-admin env deploy` writes as true and a file that leaves them out reads as true), for a checkout that has built the doorway.

Starting the app from a checkout builds it: `pnpm start` runs `apps/minds/scripts/ensure-doorway.js` before the UI build, and `apps/minds/scripts/start-desktop.sh`, the Linux launcher and the `just minds-start` recipes all end in it ([`specs/doorway-from-source/spec.md`](../../../specs/doorway-from-source/spec.md)).
Every start builds the doorway's program and its installer for a machine, and builds nothing again while what it built is what the checkout builds (about a second).
`start-desktop.sh --reopen`, which `just minds-start` runs when its app is already up, starts no new app and builds nothing.
Which else it builds follows the env the start is against, read from the `client.toml` the backend will read (`MINDS_CLIENT_CONFIG_PATH`, else production's):

- Against an env that follows the dev repository (`doorway_repository = "DEV"`, which `minds-admin env deploy` writes for a dev or ci env), it also builds a development package of this checkout's doorway, for `amd64`, and for `arm64` as well on an `arm64` computer. The first build of a package downloads what the package carries (about 170 MB, kept in `libs/doorway/.package-cache`) and takes under half a minute; a later one about ten seconds.
- Against any other env, production included, it builds no package, and the app's machines install a released doorway from the release repository.

A build that fails does not stop the start: the app runs the latchkey gateway, says so at warning level in its log, and shows a notice in its window.
A backend started with no Electron shell (`uv run minds run`) finds the doorway where the checkout's build wrote it, as the shell does.

To build it by hand, and again after a change to it:

```bash
just doorway-package
```

That writes three things to `libs/doorway/dist-package`: the doorway's installer for a machine (`install.sh`), a Debian package of this checkout's doorway for `amd64` (a development build, `imbue-doorway_<version>~dev.<time>.<hash>_amd64.deb`), and a manifest that names both.
Beside them it records a digest of what the build read (`inputs.sha256`), by which a pool bake builds the package again only once the doorway has changed.

- **This computer's gateway.** The app runs it as the doorway once the doorway is built, and runs the latchkey gateway, saying so in its log and in a notice in its window, until then.
  `MINDS_LOCAL_DOORWAY=1` or `0` (or `use_local_doorway` in the state directory's `config.toml`) says which, whatever the env's default.
  With the doorway, the backend runs it itself and tells `mngr latchkey forward` its port.
  Its owner side is a socket file in the state directory (`doorway/owner-<backend pid>.sock`), which only your user can open.
  It also has a signed listener, on a second loopback port the backend chooses (`DOORWAY_SIGNED_LISTEN_PORT`) and tells the forward (`--signed-listener-port`), which keeps a tunnel from port 1990 of each local workspace's container to it.
  The doorway signs that listener's answers with a key it makes at its first start and keeps in the state directory (`doorway/answer_key`, named to it as `DOORWAY_ANSWER_KEY_PATH`). Both ports and the socket are in the backend's startup log (`Local doorway: on (...)`).
  To see whether a local workspace has web access at the doorway, read `hosts/<host id>/web_access.json` under the latchkey directory's `mngr_latchkey/`: publishing the workspace writes it open, with the public half of the host's own client key.
  Its log lines start with `doorway:` in the app's log, at debug level.
- **A workspace's machine.** A new workspace on Vultr, AWS, GCP, Azure or Imbue Cloud gets the doorway on its machine.
  The create form has no switch for it; `POST /api/v1/workspaces` takes `use_doorway`, and a create that leaves it out gets the doorway while `use_doorway = false` creates on the gateway's package.
  An app that has no built installer (`libs/doorway/dist-package/manifest.json`) refuses `use_doorway = true`, and creates on the gateway's package.
  An existing machine on the gateway's package is moved to the doorway by the app's forward on its next provisioning pass, once the app holds the doorway's installer; a machine whose container still reaches its gateway over the reverse tunnel is left as it is, and its workspace shows "Recreate to update".
  To move one machine by hand, run `just doorway-set-machine-generation <host-id> <agent-id> <1|2>` in a shell with the env activated, which runs `mngr latchkey set-machine-generation` over that env's latchkey directory with the built package.
  A machine whose doorway has rewritten its policy in format 2 is not moved back to the gateway's package, and one that was moved back is moved to the doorway again by the forward's next pass.
- **Which doorway a machine gets.** The app's forward runs the installer on a machine that is marked for the doorway, with each provisioning pass.
  With a package built, on an env that follows the dev repository, it uploads that package and installs it every time, so a change to the doorway reaches a machine once you have built it again and the forward has made its next pass (restart the app to have one made now).
  On an env that follows the release repository the forward leaves a package the checkout holds off every machine, and says so once in its log: a machine of staging or production runs a released doorway alone. `mngr latchkey set-machine-generation` follows the same rule for the repository it is given.
  That holds for an `amd64` machine; a pass fails on a machine of an architecture no package was built for, and says which.
  `just doorway-package amd64 arm64` builds for both: a build removes the packages of the one before it, so name every architecture your machines are of.
  With the installer and no package, which is what a packaged build holds, a machine that has no doorway yet installs one from Imbue's apt repository, and a machine that has one keeps its version: the workspace's own update is what updates it.
  While that repository cannot be read, as before it is first published ([deploy/setup/doorway-repository.md](./deploy/setup/doorway-repository.md)), such a machine gets no doorway: the pass fails with the machine as it was, and is tried again with each discovery cycle.
  The repository is the env's (`doorway_repository` in its `client.toml`, which `minds-admin env deploy` writes as `DEV`, the repository of development builds, for a dev or ci env; a file that leaves it out follows the release repository), and the channel is the release channel the app itself is on.
  An env that was last deployed before `env deploy` wrote that key has none, so the app sets its machines up to follow the release repository: deploy the env again (`minds-admin env deploy`) before the app sets a machine up from it.
  A machine keeps the entry it was first given, so one that was set up to follow the wrong repository goes on updating from that one until `/etc/apt/sources.list.d/imbue-doorway.sources` is removed on it, after which the next pass writes the entry again.
  A repository that is not published leaves no entry behind: the installer takes back one apt cannot read, an update asked of the machine ends as `FAILED` with `REPOSITORY_NOT_REACHED`, and the next pass writes the entry for the repository the env then names.

A packaged build carries the doorway, and the installer with no package (`resources/doorway/machine-package/`), staged by `apps/minds/scripts/build.js`.
The app's build runs the doorway's package build with `--no-packages`, into a directory of its own: it leaves `libs/doorway/dist-package`, and the package you built there, as they are.
The design is `specs/web-desktop-consolidation/phase_7_the_doorway.md`, the signed listener's is `specs/web-desktop-consolidation/phase_9_signed_path.md`, and how a machine is installed and updated is `specs/web-desktop-consolidation/phase_10_machine_update.md`.

## Imbue-internal: developing against a dev env

Everything above is what a contributor working from the public repo needs.
Imbue developers who iterate on mngr, the workspace template, and the Imbue Studio
services together use the private operator tooling on top of it, all of
which lives outside the public mirror:

- [ ] **GNU rsync** (macOS) -- `apps/minds/scripts/propagate_changes` syncs the
      default-workspace-template worktree into a running container with
      `rsync --filter=':- .gitignore'`, a GNU rsync feature. Recent macOS
      ships Apple's `openrsync` as `/usr/bin/rsync`, which doesn't support
      it, so the sync fails. Install GNU rsync ahead of `/usr/bin` on `PATH`:

      ```bash
      brew install rsync
      rsync --version | head -1   # must NOT say "openrsync"
      ```

- [ ] **`just`** -- the private `just` recipes (`minds-install`,
      `minds-start`, `default-workspace-template-worktree`) drive the loop.

- [ ] **GitHub access to `imbue-ai/default-workspace-template`** (private) --
      `just default-workspace-template-worktree` clones it. Authenticate with
      `gh auth login` or a git credential helper (agents use `GH_TOKEN`).

- [ ] **Vault CLI + login** -- `minds-admin env deploy` reads dev-tier provisioning
      credentials (Neon, SuperTokens, ...) from HCP Vault at command time. Run
      `vault login -method=oidc` once per session; the deploy CLI applies the
      imbue HCP `VAULT_ADDR` / `VAULT_NAMESPACE` defaults itself, so login is
      all you need. Install + layout: [vault-setup.md](./deploy/setup/vault.md).

- [ ] **Gen-2 box access (only if you bake dev pool slices or run box
      commands).** The dev fleet's boxes accept management SSH only from the
      WireGuard overlay and from the connector, with a certificate the dev
      Vault SSH CA signs through your `employee` login. Once per machine:
      generate your operator key (`mkdir -p -m 700 ~/.mindsadmin/dev &&
      wg genkey | tee ~/.mindsadmin/dev/wireguard.key | wg pubkey`), open a
      PR adding the public half as a `[[management_plane.wireguard.operators]]`
      block (a free `10.112.0.x` address) in
      `apps/minds/imbue/minds/config/envs/dev/deploy.toml`, and after it
      merges ask an existing operator to run
      `uv run minds-admin wireguard sync-peers --tier dev` (one run puts your
      key on every dev box). Then `uv run minds-admin wireguard install-onetun`
      installs the userspace tunnel the tooling dials through. Runbook:
      [management-plane.md](./deploy/reference/management-plane.md).

- [ ] **Membership in the `minds-dev` Modal workspace + a matching
      `~/.modal.toml` profile.** `minds-dev` is a *separate*, workspace-bound
      Modal workspace (there's no shared dev token in Vault), so ask in
      #project-studio-engineering for an invite, then
      `modal token new --profile minds-dev` and select that workspace in the
      browser. Verify with `modal profile list`: the `minds-dev` profile must
      show workspace `minds-dev` -- a profile *named* `minds-dev` that holds a
      token for another workspace passes `minds-admin env activate --deploy` but is
      caught (with a clear error) by `minds-admin env deploy`'s preflight. Full
      detail: [environments.md](./deploy/reference/environments.md).

- [ ] **Linear credentials in latchkey.** Agents reach Linear only through
      `latchkey curl`, so without this the flake skills silently skip filing
      (`/report-incidental-flakes`, `/detect-flakes`) and `/work-on-linear` and
      `/deflake-mngr-ci` cannot run at all. Install the CLI --
      `npm install -g latchkey`, which must land at or above the
      `LATCHKEY_MIN_VERSION` in
      `libs/mngr_latchkey/imbue/mngr_latchkey/core.py`; the desktop app's
      bundled copy is named by absolute path and is not on your PATH -- then
      `latchkey auth browser linear`, or, with no GUI,
      `latchkey auth set linear -H "Authorization: <key>"` with a personal API
      key from Linear's Settings -> Security & access. Verify with
      `uv run python scripts/flake_reconcile.py list-tickets`, which is
      read-only and is the exact call the skills make. `latchkey services info
      linear` is not a substitute: 3.x moved `credentialStatus` from the top
      level into a per-account `credentials` map, so anything reading the old
      top-level field sees nothing whether or not the credential works.

With those in place, follow the **minds-dev-workflow** skill
(`.agents/skills/minds-dev-workflow/SKILL.md`; ask your agent to run it, or
read it directly) for the actual commands. It covers the whole loop:

- **First time** -- stand up a default-workspace-template worktree, then
  `vault login` and bootstrap + deploy your dev env
  (`minds-admin env activate --create --deploy dev-<your-user>` -> `minds-admin env deploy`).
- **Every startup** (fresh shell) -- activate the env, then `just minds-start`,
  which launches Electron. You create your first agent in the window it
  opens. Activation is what points the app at a dev or staging env instead
  of production: it exports `MINDS_ROOT_NAME` / `MNGR_HOST_DIR` /
  `MNGR_PREFIX` / `MINDS_CLIENT_CONFIG_PATH` for that env.
- **The first run is local on that launch.** A fresh install's first sign-in
  creates a workspace at once, on Imbue Cloud. `just minds-start` points the
  create at your local template worktree, so there that create runs on this
  computer, and with backups on it asks a new account "Set a master
  password?", which the Imbue Cloud first run never asks. To see what a new
  user sees, bake the worktree into your env's pool
  (`just pool-bake-from-worktree`) and launch with `just minds-start-pool`,
  which sets `MINDS_DEV_FIRST_RUN_ON_CLOUD=1`. The launch prints which of the
  two it does.
- **Iterate** against a running agent with `apps/minds/scripts/propagate_changes`.

The skill has the exact commands and how to find a running container's SSH port/key.
