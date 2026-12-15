### Added

- Added: With `--format jsonl`, a `pair_clearing_stale_locks` event (with `lock_files`, each a `path`, `host` and `age_seconds`) when unison refused to run over archive lock files older than any save could be and is being started again past them, and a `pair_waiting_for_lock` event (the same `lock_files` plus `wait_seconds`) when the files are young enough to be another unison's and are being given time to go away.

### Changed

- Changed: `pair_syncing` is emitted when unison has reached both replicas and started comparing them, rather than when the process is spawned, so a run that dies in its handshake or on a lock file never announces a sync that was not there.

- Changed: `UnisonSyncer.start` takes `is_ignoring_locks`, `supervise_sync` takes a `LockFileAgeReader` and the lock age threshold, and `describe_unison_exit` takes the lock files unison named.

### Fixed

- Fixed: `mngr pair` no longer dies with a bare `Unison exited with code 3` when a unison killed outright while saving its archive (the host's, by a stopped container or an out-of-memory kill; this computer's, by a kill) left a lock file behind. It reads the age of the lock files unison names, by the clock of the machine each is on: a file older than 30 seconds has outlived any save, and unison is started once more past it, which deletes the file; a younger one may be held by a unison that is saving right now, so the pairing waits until it would be that old and tries again plainly. Before, every later pairing of the same two directories failed until the file was deleted by hand. When unison does end over a lock, the error now names the lock files and their hosts.
