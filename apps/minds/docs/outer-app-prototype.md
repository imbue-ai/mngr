# The outer app prototype

The prototype shows the desktop app's own pages, in every state they can be in, without a backend, a workspace, or an account. Use it to review the design of the outer app (the titlebar, home, settings, the create flow, and the overlays) one state at a time, and to see a change to a view or to `style.css` as you make it.

## Running it

You need, once per machine:

- Node 24 or later (`node --version`).
- pnpm, through Node's corepack: `corepack enable`. Without it `pnpm` is not found, and `corepack pnpm` works in its place.
- uv, which generates the front end's types from the desktop backend (`brew install uv`), and the repo's environment: `uv sync --all-packages` from the root of the checkout.

Then, from the root of the checkout:

```
just minds-prototype
```

and open http://localhost:5180. The recipe installs the front end's packages, generates its types, fetches the brand fonts, and starts Vite's dev server, so an edit to a view or to `frontend/src/style.css` shows without a reload. It runs until you stop it (Ctrl+C). If port 5180 is taken, Vite says so and stops.

The brand fonts (ABC Diatype, Diatype Mono, Diatype Semi-Mono and Caslon Ionic) come from imbue.com into `frontend/src/fonts/`, which needs the network on the first run. With `STUDIO_FONTS_OPTIONAL=1` a failed fetch only warns, and the pages fall back to the system's fonts.

### Trying a pull request's changes

Check out the pull request's branch and run the recipe again; it picks up the branch's packages and types:

```
gh pr checkout <number>
just minds-prototype
```

To see a change from another branch in the prototype, check out that branch, or merge the prototype's branch into it, before running the recipe: the prototype shows whatever front end is checked out.

## Using it

The panel in the bottom-right corner picks what is shown:

- **The state.** The states are split into categories (Home, Workspace, Window & notices, Create, Creating progress, First run, Settings, Requests & help, and Styleguide, which opens the outer app's styleguide page with every token and component), chosen from a dropdown, and the list below it shows the category's states under their groups, numbered within each group, with the one shown highlighted. Search finds a state in any category. Previous and Next (Alt+Left and Alt+Right) step through the current category, and Alt+Up and Alt+Down move to the previous or next category. Each state loads the app from scratch, the way it would start up in that state.
- **The theme**, light or dark.
- **The window chrome**: macOS traffic lights, the drawn buttons that Windows and most Linux desktops get, a Linux native frame, or a plain browser tab.
- **The controls** (folded away until opened, and open while one is set), which change the app's surroundings on top of whichever state is shown: the network (offline, the network blocking SSH, lost contact with the workspaces, reconnecting to the app), the accounts signed in, the notifications and waiting requests, and whether an app update is downloaded. Each starts at "As the state has it", which leaves the state alone. Reset controls puts them all back.

The panel lists any request the state leaves unanswered. That usually means the state is missing an answer, not that the page is broken. Hide the panel to see the whole page; the pill it leaves behind names the current state.

To link to a state, add `?scenario=<id>` to the address, and a control's option by the control's name, for example http://localhost:5180/?scenario=home-empty&network=offline. Copy link in the panel copies the address of what is shown.

## Staging it in a Studio workspace

To let others review the states without running anything, serve a build of the prototype from a Studio workspace and share that app's link.

```
just minds-prototype-build
```

This writes `frontend/dist-prototype/`, a directory that serves itself with Node alone: `node dist-prototype/serve.mjs` serves it at http://127.0.0.1:5181, or at `PROTOTYPE_HOST` and `PROTOTYPE_PORT` when they are set. Any address of the app's routes loads the prototype, as on the dev server. The directory also holds the workspace app's manifest (`app.toml`, from `frontend/prototype-workspace/`) and its icon.

To put it in a workspace, copy the directory in as `system/apps/outer_app_prototype/` and register it. For a workspace of the installed Studio, point `mngr` at Studio's own state first:

```
export MNGR_HOST_DIR="$HOME/Library/Application Support/Imbue Studio/production/mngr" MNGR_PREFIX=minds-
uv run mngr rsync ./apps/minds/frontend/dist-prototype/ system-services@<workspace>:system/apps/outer_app_prototype/
```

In the workspace, commit the directory, then:

- on a template with `app-install`, run `uv run --no-sync app-install add outer_app_prototype`, which reads the manifest's `[run]` table;
- on an older template, add a program file under `system/supervisord.conf.d/` that registers the manifest with `forward_port.py --manifest` and runs `node system/apps/outer_app_prototype/serve.mjs` with `PROTOTYPE_PORT` set to a free port, as the template's other apps do.

To share it, publish the workspace from its Share page and grant the "Outer app prototype" app to the people reviewing it, for example the `imbue.com` domain. A published workspace admits only the people granted, each signed in to an Imbue account, so a link is never open to everyone. To update the staged copy, build again, copy again, and commit; the server reads the files on each request, so a reload shows the new build.

## How it works

The prototype is a third build of the front end, next to the desktop and web builds (`frontend/vite.prototype.config.ts`). It runs the real `Shell` and pages. The build swaps `frontend/src/platform/current.ts` for `current.prototype.ts`, which supplies three things:

- the desktop's own adapter, over a fake `fetch` (`platform/prototype/fakeBackend.ts`) that answers each request from the state's canned answers
- a feed that seeds the stores from the state's bootstrap and then never changes them
- a stand-in for the Electron preload surface (`platform/prototype/fakeNative.ts`), so the titlebar draws each desktop's window controls and the update card works

## Adding a state

States live in `frontend/src/platform/prototype/scenarios/`, in one module per surface. A new group of states goes into one of the picker's categories (`SCENARIO_CATEGORIES` in `scenarios/index.ts`); `index.test.ts` fails on a group no category lists. A state (`Scenario` in `platform/prototype/scenario.ts`) names:

- the route it opens on
- how it changes the base snapshot of the stores (`fixtures.ts`)
- the answers it gives ahead of the defaults
- optionally, an `afterStart` step that opens a menu, a dialog, or a panel that only a click reaches

A control (`platform/prototype/controls.ts`) is a list of options, each a change to whatever state is shown, made of the same parts: a change to the snapshot, answers given ahead of the state's, and the shell's update or reconnecting state. Add an option there, rather than a state, for anything that can be true on any screen.

Answers are typed against the model types they stand for. When the app's wire types change, `pnpm run check` fails on a state that has fallen out of date, so a stale state never renders silently wrong.
