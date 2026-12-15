A request to a machine's doorway (such as this computer's periodic announcement) that finds the doorway's owner socket missing, or refusing connections (curl exit status 7), now fails with `DoorwayNotRunningError`, a `DoorwayOwnerRequestError`. Before, it failed with a bare `mktemp` or curl message. The same remote command reports what the machine says about the doorway at that moment:

- the `imbue-doorway` unit's state, result, last exit code and status, restart count, and how long ago it went inactive and last became active

- the `imbue-doorway-update` unit's state and result, whether an update run was left unfinished, and how long ago the updater last wrote its state

- the package version the doorway was last started under, next to the version dpkg has installed

The discovery handler's error report carries all of these fields, which tells an OOM kill, a crash and an update's restart apart. How the error is classified does not change: it is still reported at error level the first time it happens.
