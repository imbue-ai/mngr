# Changelog - doorway

A concise, human-friendly summary of changes for the `doorway` project. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New project `libs/doorway`: one Node.js program that embeds the latchkey gateway (latchkey 3.30.1 as a library) and replaces the `latchkey gateway` process, its extension files and a machine's shell commands. It runs as `doorway desktop` on the user's computer and `doorway machine` on a workspace's machine, answers `GET /doorway/v1/status` with the operations it serves, and offers the owner's operations under `/doorway/v1/` (`snapshot`, `catalog`, `credentials/*`, `services/*`, `policy/*`, `requests/*`, `devices/*`, `browser-state.export` and `browser-state.import`), each applied whole and idempotent, with `{code, error, detail}` refusals. A machine's policy is format 2 (third-party grants only, migrated from format 1), and a machine keeps its agents' permission requests and its web sign-in browser state itself.
- Added: A second listener (port 1990 on a machine) through which the web client reaches a doorway: a request is signed with the workspace's owner key and sealed to the doorway with HPKE, an answer is signed with the doorway's own Ed25519 answer key, a body of up to 8 MiB is accepted once its signature verifies, and the `machine.web-access` and `machine.gateway-password` owner operations open and close it.
- Added: The `imbue-doorway` Debian package (amd64 and arm64, self-contained, built offline from pinned digests). `install.sh` installs it from Imbue's signed apt repository, by exact version when given one, and `POST`/`GET /machine/update` start and report an update to the version a workspace's template names, which a systemd unit runs with rollback on failure. Both keep the doorway's apt indexes in `/var/lib/imbue-doorway/apt-lists` and refuse an index of another suite than the one they asked for.
- Added: Owner operation `requests/grant-limited` (status `requests.grant-limited`) grants a third-party permission request for a set number of uses, kept in `limited_grants.json` without changing the policy; such grants apply only to requests the policy refuses, spend a use before sending (failures and dry runs included), appear in the snapshot as `limited_grants`, and are removed by `policy/revoke` and `credentials/clear`.

### Changed

- Changed: The doorway depends directly on `@imbue-ai/detent`, pinned to the version latchkey ships.
