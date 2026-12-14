# Changelog - mngr_wait

A concise, human-friendly summary of changes to the `mngr_wait` project. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

## [v0.3.0] - 2026-12-14

### Changed

- Changed: `mngr wait <agent>` with no states waits through `RUNNING_BACKGROUND` until nothing but the user will move the agent.

## [v0.2.1] - 2026-10-28

## [v0.2.0] - 2026-10-22

### Changed

- Changed: `mngr wait --host` treats `UNAUTHENTICATED` as non-terminal (like `UNKNOWN`) and keeps polling; terminal host states are now `STOPPED`, `PAUSED`, `CRASHED`, `FAILED` and `DESTROYED`.

- Changed: A TARGET agent or host id that matches nothing exits 8 (`EXIT_CODE_TARGET_NOT_FOUND`) instead of 1; an unmatched name still exits 1.

## [v0.1.14] - 2026-06-18

## [v0.1.13] - 2026-06-16

## [v0.1.12] - 2026-06-16

## [v0.1.11] - 2026-06-15

## [v0.1.10] - 2026-06-13

## [v0.1.9] - 2026-06-08

## [v0.1.8] - 2026-06-05

## [v0.1.7] - 2026-06-01

## [v0.1.6] - 2026-05-28
