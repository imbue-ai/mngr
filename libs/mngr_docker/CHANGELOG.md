# Changelog - mngr_docker

A concise, human-friendly summary of changes for the `mngr_docker` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Fixed

- Fixed: Starting, restoring or snapshotting a Docker host no longer drops the work and source dirs recorded in the container's own `data.json`, so `mngr destroy` on agents created by an in-container mngr removes their worktrees again.

## [v0.2.0] - 2026-12-14

### Added

- Added: The docker provider publishes ports declared with `mngr create --publish`, recording them as `host.published_endpoints` and replaying them on snapshot restore (published-ports contract).
- Added: A provisioned host container runs the image's `/usr/local/bin/mngr-container-start-hook`, detached, after restarting sshd on every container (re)start.
- Added: The provider's unreachable-daemon error names the fix ("start Docker", or "start Docker on <host>" for a remote daemon).
- Added: `mngr upgrade` upgrades agents on Docker hosts over SSH, skipping those on a stopped Docker host (with the `mngr start` command) without starting it.
- Added: Diagnostic logs for `ssh://` daemons: failed docker-py client builds (exception class, whether during API version negotiation, whether the SSH connection was released; repeated unreleased failures logged at info on a doubling schedule) and provider close (transport still active, via `ProxyCommand`). No hosts, addresses or `ProxyCommand` strings are logged.

### Fixed

- Fixed: A failed SSH connect to an `ssh://` daemon raises `ProviderUnavailableError` instead of escaping as paramiko's `SSHException` or `OSError`, which killed the latchkey discovery worker.
- Fixed: A provider reached over `ssh://` through a `ProxyCommand` no longer leaks the proxy process (about four file descriptors a minute in a long-running `mngr observe` while the daemon is unreachable).

## [v0.1.1] - 2026-10-28

## [v0.1.0] - 2026-10-22

### Added

- Added: New `imbue-mngr-docker` plugin holding the docker provider, split out of `imbue-mngr`. `mngr create @.docker`, `mngr docker resize`, `mngr help docker_usage` and `[providers.docker]` settings are unchanged but need the plugin (`uv tool install imbue-mngr --with imbue-mngr-docker`, or `mngr plugin add imbue-mngr-docker`). The docker error classes moved to `imbue.mngr_docker.errors` (names unchanged); the backend registers lazily, so `mngr --help`, `mngr config` and `mngr list` no longer import the docker SDK.

- Added: Create steps reported on the structured progress stream (`--format jsonl`): `docker.build` (advancing per Dockerfile stage) or `docker.pull`, `docker.start_container`, `docker.wait_ssh`.

- Added: Docker discovery reports each host's recorded size (`DiscoveredHost.size`), carried in the `mngr observe` stream.

- Added: `DOCKER_HOST_ACCESS_MANIFEST` (`constants.py`) publishes the per-host key layout (`keys/host_keys/<host uuid hex>/`, pins in `keys/known_hosts`).

### Changed

- Changed: Configuring a host's sshd logs, at info, the fingerprints of the keys replacing its `authorized_keys`.
