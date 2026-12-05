# Changelog - doorway

A concise, human-friendly summary of changes for the `doorway` project. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New project `libs/doorway`: one Node.js program embedding the latchkey gateway (latchkey 3.30.1 as a library), replacing the `latchkey gateway` process, its extension files and a machine's shell commands; runs as `doorway desktop` on the user's computer and `doorway machine` on a workspace's machine, with `GET /doorway/v1/status`.
- Added: Owner operations under `/doorway/v1/` (`snapshot`, `catalog`, `credentials/*`, `services/*`, `policy/*`, `requests/*`, `devices/*`), each applied whole and idempotent, with `{code, error, detail}` refusals; machines use policy format 2 (third-party grants only, migrated from format 1) and keep their agents' permission requests themselves.
- Added: A signed listener (port 1990 on machines) through which the web client reaches a doorway: requests are owner-signed and HPKE-sealed, answers are signed with the doorway's own Ed25519 answer key; `machine.web-access` and `machine.gateway-password` owner operations control it.
- Added: Self-update for machines: the `imbue-doorway` package (amd64/arm64, self-contained, built offline from pinned digests) installs from Imbue's signed apt repository via `install.sh`; `POST`/`GET /machine/update` start and report an update, which a systemd unit runs with rollback on failure.
- Added: `browser-state.export` and `browser-state.import` operations keep a machine's web sign-in browser state between sign-ins; the signed listener accepts bodies up to 8 MiB after verifying the signature.
- Added: Owner operation `requests/grant-limited` (status `requests.grant-limited`) grants a third-party permission request for a set number of uses, kept in `limited_grants.json` without changing the policy; such grants apply only to requests the policy refuses, spend a use before sending (failures and dry runs included), appear in the snapshot as `limited_grants`, and are removed by `policy/revoke` and `credentials/clear`.

### Changed

- Changed: The doorway depends directly on `@imbue-ai/detent`, pinned to the version latchkey ships.
