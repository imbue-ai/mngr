# Backup retention for destroyed workspaces

When a workspace is destroyed, its backups are not deleted immediately: they are kept for **30 days** and then reaped automatically. Within that window you can download them or delete them early; after it, they are gone for good. There is no opt-out -- downloading within the window is the escape hatch.

The retention window is a fixed constant served by the connector (`GET /policies/destroyed-workspace-backups`); the desktop client falls back to 30 days when the endpoint is unreachable.

## What is kept, and what reaping deletes

A destroyed workspace's backup consists of three things:

- its **repository** in the backup store (imbue_cloud backups only; the `<user>/<workspace-id>/` prefix of the tier's `backups-<tier>` R2 bucket, served by the `backup-store-<tier>` Worker -- see `specs/backup-store/spec.md`), or, for a workspace that has not migrated off the pre-backup-store layout yet, its own legacy R2 **bucket** (`<account-prefix>--<workspace-id>`, or `<account-prefix>--<host-id>` for the oldest ones),

- its synced **workspace record** (the tombstone, `state = destroyed`, stamped with `destroyed_at` by the connector),

- the local canonical **`restic.env`** under the Imbue Studio data dir.

Reaping deletes them in strict order -- repository first (the store deletes its objects in bounded, resumable passes; a legacy bucket is emptied client-side, then destroyed), then the record, then the env -- so a failed repository delete always leaves the row for a retry, and nothing is ever half-deleted from the user's point of view.

Bring-your-own backends (your own S3 bucket via an API key) are never reaped at the repository level: only the record and the local env are cleaned up; your data stays until you remove it.

## The two reapers

- **Client-side** (all workspace types: docker, lima, imbue_cloud, BYO-cloud): a reap pass runs every 30 minutes inside the desktop client's sync loop (plus once shortly after startup), capped at a handful of reaps per pass. It skips any backup with an in-flight download. Reap and eviction events are recorded under `events/backup_reaper/events.jsonl` in the Imbue Studio data dir.

- **Server-side backstop** (imbue_cloud only): the connector runs an hourly reap cron so leftovers are reclaimed even when no client is running. It also ages *orphan* repositories (repositories in the store that no record references, and legacy buckets likewise) from a first-seen stamp -- which doubles as a rollout grace period for pre-existing leftovers.

Both reapers are idempotent, so they never conflict; whoever runs first wins.

"Remove from this list" on a workspace-list row does not delete a record that holds anything to recover: it is tombstoned like a destroyed workspace, so it moves to Recently destroyed and its backups stay downloadable through the window. Only a record with nothing to recover is deleted outright.

Any record tombstoned for longer than the window is reapable regardless of how it was tombstoned (explicit destroy or absence detection) -- the window itself is the safety margin for local workspaces, and a workspace that reappears in discovery is resurrected (clearing the clock) before it can ever be reaped.

The one exception is an imbue_cloud workspace whose pool lease still exists: its record is never removed (and cannot be removed from the list) until the lease is released, because that tombstone is what the connector's lease-vs-record sweep acts on to finish a destroy whose release failed. The connector's reaper skips such a tombstone entirely; the client-side reaper has no view of the lease, so it may still reap the backup repository at the window, but the connector refuses the record's removal (`lease_active`) and the reaper retries it on later passes. Releasing the lease -- through destroy, or the operator's `minds-admin workspaces release` -- is what frees the record for the reaper.

## Quota-pressure eviction

Asking Imbue Cloud for a workspace's backup repository can hit the account's repository-count or storage quota. Instead of failing, the client **evicts**: it force-destroys the oldest destroyed workspace's backup (something the reapers would delete anyway -- past-window first, then within-window early if needed) and asks again, until the repository is issued or nothing is left to evict. Eviction is silent (the Recently destroyed page reflects it); live workspaces' data is never touched automatically.

Two things evict. The desktop client's backend does wherever it asks Imbue Cloud for a repository: at the end of a create, when backups are turned on or moved to Imbue Cloud for a workspace on a template from before workspaces set up their own backups, and when a workspace's backups are moved from a legacy bucket to the backup store. It skips a backup that is being downloaded on this computer, and removes the evicted workspace's record and this computer's copy of its credentials with the repository. A workspace that moved its backups to other storage keeps both: only the repository it left is deleted. An open window does for a workspace that awaits its storage, through Imbue Cloud. It asks the backend first which backups are being downloaded on this computer and skips those too, taking the next oldest; when the backend does not tell it, it evicts nothing and the workspace is left without storage. It deletes the repository alone: the client-side reaper's next pass removes the record and the local copy of a destroyed workspace whose repository is gone, so the workspace leaves the Recently destroyed page within half an hour.

A plan with nothing left to evict, or an eviction that fails, leaves the workspace without storage for its backups. The workspace says so itself (its backup setup reads as awaiting storage): its card on the home page and its Backups page say its backups are not running, an open window asks again by itself, and after about an hour Imbue Studio raises one notification that opens the Backups page.

## The "Recently destroyed workspaces" page

Linked from the home page's Workspaces tab, under its sections (`/workspaces/destroyed`):

- every tombstoned workspace still inside the window, newest first, with a days-until-deletion countdown;

- **Download** (the latest snapshot as a zip) -- works from any signed-in device that can decrypt the record's synced secrets; rows needing the sync master password show an unlock hint;

- **Delete backup now** (with an inline confirmation) -- frees quota before the window expires;

- orphan backups this device holds with no record ("this device" rows) with the same affordances (delete requires the owning account to be signed in).

Restoring is not offered -- these workspaces no longer exist; the download is the escape hatch.

On the web the page lists each destroyed workspace whose backup is still kept, with the backup's size and the same countdown, and offers **Delete backup now**. It offers no download: reading a backup needs restic and the workspace's credentials on the user's computer, so a download is done from the desktop app.

## Related knobs

- The mngr profiles Imbue Studio manages set `default_destroyed_host_persisted_seconds = 30 days` (mngr's own default is 7), so destroyed mngr host records age out together with the backups.

- Ops: `POST /admin/sweep/backup-retention` on the connector runs a reap pass on demand (`?dry_run=1` lists candidates; `?window_seconds=0` reaps fresh tombstones -- used by the deployment test). `mngr imbue_cloud backup-repo destroy <workspace-id>` is the manual per-repository lever (`mngr imbue_cloud bucket destroy <name> --force` for a legacy bucket).

## Legacy buckets

Workspaces backed up before the backup store each had their own R2 bucket with its own Cloudflare API token. A desktop migrates such a workspace to the store the next time it sees it online (the old bucket is frozen read-only and stays listed as "previous storage" for restores until the reap removes it, after which the desktop drops the row and the archived credentials); ninety days after the store ships, `minds-admin backups reap-legacy-buckets` (`--dry-run` first) runs the connector's `POST /admin/sweep/legacy-buckets`, which empties and deletes every legacy bucket whose record is destroyed, absent, or already migrated and revokes its token. A bucket an ACTIVE record still names (a desktop that has not been online since) is left alone so that workspace migrates normally when its desktop returns.
