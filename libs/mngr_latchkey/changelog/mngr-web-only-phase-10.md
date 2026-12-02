A machine that runs the doorway is installed from Imbue's apt repository (`specs/web-desktop-consolidation/phase_10_machine_update.md`).

- A provisioning pass sends such a machine the doorway's installer, with the repository and the channel to follow. It installs the doorway where the machine holds none that can update itself, and afterwards leaves the machine's version to its workspace's update, which asks the doorway for it.

- A build that holds a package of its own for the machine's architecture, as a checkout does after `just doorway-package`, uploads and installs that package on every pass, and tells the installer its version, so that the command sent again after a lost connection is not taken for an install where the first one failed. One that holds packages for other architectures alone fails the pass and says which architecture was not built.

- `mngr latchkey forward` and `mngr latchkey set-machine-generation` take `--doorway-repository` (`release` or `dev`) and `--doorway-channel` (`stable`, `beta` or `alpha`), beside `--doorway-package-directory`, whose directory now holds the installer and a manifest that names it and any packages built with it.

- The pass's first command also reads the machine's Debian architecture.

- A pass whose machine could not read the doorway's repository is tried again with each discovery cycle and reported once if it goes on failing, as a pass that met an outage is.

- A pass warns of a machine its install left with no apt entry for the doorway, because the repository holds no index apt accepts: that machine can update its doorway from nowhere until a later install finds the repository there.

- Skipped plugins are reported for the `mngr-latchkey` package alone: the doorway's package carries its plugins.

- `mngr latchkey set-machine-generation` says, when the install that follows the mark fails, that the machine was left marked as the new generation, and how to finish the move or go back.
