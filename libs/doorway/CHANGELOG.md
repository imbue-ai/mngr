# Changelog - doorway

A concise, human-friendly summary of changes for the `doorway` project. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: New project `libs/doorway`: one Node.js program that embeds the latchkey gateway (latchkey 3.30.1 as a library) and replaces the `latchkey gateway` process, its extension files and a machine's shell commands. It runs as `doorway desktop` on the user's computer and `doorway machine` on a workspace's machine, answers `GET /doorway/v1/status` with the operations it serves, and offers the owner's operations under `/doorway/v1/` (`snapshot`, `catalog`, `credentials/*`, `services/*`, `policy/*`, `requests/*`, `devices/*`, `browser-state.export` and `browser-state.import`), each applied whole and idempotent, with `{code, error, detail}` refusals. A machine's policy is format 2 (third-party grants only, migrated from format 1), and a machine keeps its agents' permission requests and its web sign-in browser state itself.
- Added: A second listener (port 1990 on a machine) through which the web client reaches a doorway: a request is signed with the workspace's owner key and sealed to the doorway with HPKE, an answer is signed with the doorway's own Ed25519 answer key, a body of up to 8 MiB is accepted once its signature verifies, and the `machine.web-access` and `machine.gateway-password` owner operations open and close it.
- Added: The `imbue-doorway` Debian package (amd64 and arm64, self-contained, built offline from pinned digests). `install.sh` installs it from Imbue's signed apt repository, by exact version when given one, and `POST`/`GET /machine/update` start and report an update to the version a workspace's template names, which a systemd unit runs with rollback on failure. Both keep the doorway's apt indexes in `/var/lib/imbue-doorway/apt-lists` and refuse an index of another suite than the one they asked for.
- Added: Owner operation `requests/grant-limited` (status `requests.grant-limited`) grants a third-party permission request for a set number of uses, kept in `limited_grants.json` without changing the policy; such grants apply only to requests the policy refuses, spend a use before sending (failures and dry runs included), appear in the snapshot as `limited_grants`, and are removed by `policy/revoke` and `credentials/clear`.
- Added: `scripts/build-package.mjs --with-program` builds the doorway program alongside the installer (with `--no-packages`), and with `--if-stale` rebuilds only when the inputs recorded in `dist/inputs.sha256` changed.
- Added: `released-inputs.json` records a digest of each released version's build inputs (0.1.0 through 0.1.4); the doorway's tests fail when `package.json` names a released version but the checkout differs, so the first change after a release must raise `version`. `node scripts/print-released-inputs.mjs` prints the record line for a checkout.

### Changed

- Changed: The doorway depends directly on `@imbue-ai/detent`, pinned to the version latchkey ships.
- Changed: The `dev` repository moves to `https://doorway-dev-repository.imbue-backups-dev.workers.dev/doorway/dev` (dev tier's Cloudflare account); `release` stays at `https://apt.imbuepackages.com/doorway/release`. A machine with an existing sources entry keeps its address.
- Changed: The package and installer carry the release keyring from the 2026-12-07 key ceremony (certify-only primary key, two non-expiring signing subkeys: one in use and a standby), replacing the provisional key.
- Changed: A machine's doorway update bounds its waits below the workspace update's ten minutes: five minutes to prepare the install (index read and package downloads included), dpkg's lock until seven minutes after the start (at least 30 s for a rollback install), ending as `FAILED` with `REPOSITORY_NOT_REACHED` or `INSTALL_FAILED`. The installer ends each package-list read after two minutes (`REPOSITORY_NOT_READ`).
- Changed: Updates and first installs satisfy the doorway's dependencies from the machine's own sources first (`apt-get satisfy`), so a release may add or raise a dependency; a plan that would remove the container runtime, SSH server or kernel is refused as `INSTALL_FAILED`.
- Changed: The machine unit sets `MemoryMax=384M` (no swap) and `OOMScoreAdjust=1000`. The machine gateway accepts request bodies of at most 64 MiB (16 MiB through version 0.1.2, 32 MiB through 0.1.4; 413 above, so a larger git push through it fails; the desktop doorway keeps 512 MiB), and a request fanned out to several desktops, and each desktop's response, is capped at 1 MiB.
- Changed: Version 0.1.1 bundles latchkey-curl-shims v0.8.1, whose curl router reads the `curl --config` file latchkey passes, so `X-Imbue-Impersonate` requests get Chrome impersonation and desktop routes are followed (v0.7.1 sent every request to the system curl).
- Changed: Version 0.1.2 is released, loading latchkey 3.32.0 (with detent 1.19.0) as its library.
- Changed: Version 0.1.3 loads latchkey 3.33.1 (detent 1.20.0), which streams responses, and hides latchkey's new built-in `google-chat` service beside `notion`.
- Changed: Version 0.1.4 is released, loading latchkey 3.33.2 (detent 1.20.2), which streams a request's body into curl; the bundled catalog's Granola permission descriptions now mention search.
- Changed: Version 0.1.5 is released, carrying the machine gateway's 64 MiB body limit.

### Security

- Security: The bundled `curl-impersonate` is built from upstream v2.3.3 (curl 8.23.0, brotli 1.2.1), fixing published vulnerabilities in its bundled libraries.
- Security: Version 0.1.6 bundles latchkey-curl-shims v0.9.0 (was v0.8.1), carrying curl 8.24.0's fixes for nine published vulnerabilities and a `serde_json` update past three advisories.
