Fixes found by testing every Settings page on the desktop app and the web client, and release tests that keep testing them.

- On the web, a workspace opened by its own address or reloaded is now given what it holds of its account's settings (the profile, the timezone when it has none, the account's update settings), as one opened from its home-page card is. A workspace shared with the account and opened the same way no longer keeps its "connecting" cover.

- The web offers no restart, resize or removal on a workspace that has no machine of Imbue Cloud's (one a computer of the user's runs, or one on a cloud account of the user's own): the home card has no run control and names the computer as the host, and Settings > General says where the workspace runs and that it is restarted, resized and removed from the desktop app.

- The machine-size form keeps both of two changes made in quick succession; the second no longer undoes the first.

- The Backup page says a destroyed workspace's backups are kept for 30 days and then deleted only when the workspace backs up to Imbue Cloud's storage, and the Remove dialog says whose storage it speaks of.

- No element of Settings carries the id `null` any more: the machine's size line has an id of its own, and the Account tab's pane is no longer redrawn into the other tabs'.

- Run from source on Ubuntu 24.04 or later, the app no longer aborts as it starts. `install-linux.sh` installs an AppArmor profile that lets the checkout's own Electron sandbox its processes, and `start-desktop.sh` stops with the command that installs it where Electron could sandbox nothing (`apps/minds/docs/dev-setup.md`).

- New release tests, `apps/minds/test_settings_e2e.py`, change the settings of a workspace on this computer and of an Imbue Cloud workspace through the desktop app, and of a web-created workspace through the web client, and check where each landed: the workspace's own files or routes, the machine's container, the connector, or the app's state directory. A fourth test there creates a workspace on this computer under an account and checks that the web client lists it as one it can open and offers no restart, resize or removal on it. They run in the snapshot stage on release dispatches.

- The test helpers that create, list and delete accounts on the SuperTokens core, and the one that asks whether an env's app is there, ask again when the core answers that the env's app is not found. The dev tier's core holds every dev and CI env's app, and for a few milliseconds while any of them is created or removed it answers so for all the others, which failed a test's account setup now and then.
