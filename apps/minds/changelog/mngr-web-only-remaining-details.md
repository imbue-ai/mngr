Imbue Studio now tells you when a workspace's backups have kept failing, with no window open.

- A workspace whose backups have been failing, out of storage, or not running for an hour raises one notification that opens its Backup page ("Backups are failing", or "Backups are out of storage" when your plan has no room for them). No second one follows until a backup has succeeded. Until now only its card and its Backup page said so.

- The hour is counted from the first time the running app reads the workspace's backups as failing, so backups that were already failing when the app started are reported an hour later. A stopped workspace, and one on a template from before workspaces reported their backup runs, raise none.
