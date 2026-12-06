- A machine's update of its doorway, and the installer's first install of one, now give the doorway what it depends on from the machine's own sources before the doorway is installed: apt installs what the machine lacks and upgrades what is too old (`apt-get satisfy`). The update does so before it downloads the doorway's package, which it now downloads after it has kept the package to go back to: apt resolves what a package depends on before it downloads it. A release may therefore add a dependency or need a newer version of one, where such an update failed as `INSTALL_FAILED` before.

- A plan that would remove the machine's container runtime, its SSH server or its kernel is refused. That, sources that do not offer what the doorway depends on, and a dependency that cannot be downloaded or installed end an update as `FAILED` with `INSTALL_FAILED`, with the doorway as it was.

- The README says what a release may depend on, and a test holds the package's relations to no upper bound.
