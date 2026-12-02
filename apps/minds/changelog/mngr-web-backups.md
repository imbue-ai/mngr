A workspace's backups are visible and usable on the web, and its Backup page says more on the desktop too.

- The Backup page says whether a backup is running, when the last one succeeded, and why backups are failing or out of storage, from the workspace's own account of its backup runs, and an open page lists the backups again once another has succeeded. A workspace's card says "Backups not running" for backups that fail, are out of storage or have gone stale, as it already does for a setup that failed.

- "Back up now" starts a backup, and a select sets how often backups run: every hour, every six hours or every day.

- The web lists a workspace's backups, on its Backup page and on the backup history page, and downloads one as a zip that the workspace builds and streams. Restoring stays on the desktop, and the web says so.

- The web has the page of recently destroyed workspaces, with each backup's size, the days it has left and Remove. A download of one stays on the desktop.

- On the web, the Backup page of a workspace that does not answer says to start it, and draws its backups once the workspace answers; one on an older version keeps its switch and says to update it.

- The sentence the web gives for a failed machine no longer promises a restore into a new workspace, which the desktop does not have: its backups can be downloaded from the desktop app.

- On the desktop, a running workspace's backups are listed by the workspace itself where it can, which is faster than listing them on this computer; a workspace that is stopped is listed here as before.

- The capability `hasBackupBrowsing` is replaced by `hasBackupRestore` and `hasBackupServiceCheck`, which name what a platform cannot do.
