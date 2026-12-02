A workspace's update also updates its machine's software (`specs/web-desktop-consolidation/phase_10_machine_update.md`).

- A workspace's update, run by an agent in the workspace, asks the workspace's machine for the software its template was released with before it changes anything, so one update covers both, whether an owner started it or its schedule did. No client asks a machine to update.

- A workspace's Updates tab names the version of its machine's software under the workspace's own, for a workspace whose machine reports it, on the desktop and on the web. When the machine's last update did not apply, one line says so, with the end of the install's log under "See details".

- The machine client has an `update` group with one read, over the doorway's new owner operation.

- On the web, an action a machine's software is too old for says that the workspace has to be updated first, which updates its machine's software.

- The app ships the doorway's installer and no package: a machine that is to run the doorway installs it from Imbue's apt repository, `release` or, on a development or CI env, `dev` (`doorway_repository` in `client.toml`), on the channel the app itself follows. A checkout that ran `just doorway-package` installs the package it built, on every pass. A checkout that still holds the package directory of an earlier build of the doorway, whose manifest the forward refuses, offers the doorway to no machine and says to build it again.

- `apps/minds/release-channels.toml` documents the tables that say which doorway release each channel serves and the digests of each release's packages. None is declared yet. A template release that names a doorway version is refused for a channel that does not serve that doorway yet.

- The release runbook gains a step that releases and promotes the doorway, a setup page describes the repository and its keys (`docs/deploy/setup/doorway-repository.md`), and the runbook says that no desktop release is cut from a `main` that holds phases 7 to 9 of the consolidation without phase 10.
