# Unabridged Changelog - mngr_docker

Full, unedited changelog entries consolidated nightly from individual files in `libs/mngr_docker/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-14

ty 1.0 renamed `unresolved-attribute` to `missing-attribute`, so the disconnect test's `ty: ignore` comment uses the new name, and the comment beside it that repeated the rule's name is removed. Type-checker-only; behavior is unchanged.

Starting a stopped Docker host, restoring one from its snapshot, and creating or deleting a snapshot of a running one keep the work and source dirs listed in the container's own `data.json`. An mngr running inside the container (a workspace's `local` provider) records the worktrees it creates only in that file, and each of these used to overwrite the file with the provider's copy, which never had them. Afterwards, `mngr destroy` on such an agent left its worktree on disk, since garbage collection removes only dirs the file lists, and the branch the worktree held could not be deleted. They now take those two lists from the container's file when the file's `host_id` is the host's own, so the provider's record learns them too. A missing or unparseable file, or one another host wrote (such as in the image a new host is created from), keeps the record's. The name, snapshots and every other field still come from the provider's record.

## 2026-12-01

New logs for a docker provider whose daemon is reached over `ssh://`:

- When building its docker-py client fails, a debug line records the exception class, whether the failure came during API version negotiation (after the SSH connect succeeded), and whether the connection the failed build dropped was released. A failed build that got past the SSH connect and leaves that connection unreleased is numbered, and is logged at info the first time and at every doubling after that (1, 2, 4, 8, ...), so a daemon that keeps failing every discovery poll leaves a few info lines rather than one per poll.
- When the provider is closed, a line records whether the client's SSH transport was still active and whether it ran through a `ProxyCommand`. It is at debug when the transport is active and at info when it has already ended or is gone. If closing raises a paramiko `SSHException`, its class is logged at info before it propagates.

No host names, addresses or `ProxyCommand` strings are logged.

## 2026-11-23

`mngr upgrade` upgrades agents on Docker hosts over SSH and skips those on a stopped Docker host, with the `mngr start` command, without starting it.

## 2026-11-18

A docker provider whose daemon is reached over `ssh://` now reports a failed SSH connect (a rejected handshake, a missing `ProxyCommand`, a refused connection) as `ProviderUnavailableError`. Before, paramiko's `SSHException` or `OSError` escaped docker-py unwrapped. That skipped the handlers that clean up a half-built provider, and killed the latchkey discovery worker that hit it.

A docker provider reached over `ssh://` through a `ProxyCommand` no longer leaks the proxy process from its own docker-py client. Before, each failed SSH connect, and each close of a working client, left three open pipes and an unreaped child until a full garbage collection. Discovery rebuilds the provider on every poll while it is unreachable, or while its daemon has no mngr state container yet, so a long-running `mngr observe` leaked about four file descriptors a minute. The error reported for such a failed connect keeps its message and exception type but no longer carries the docker-py and paramiko stack trace.

## 2026-11-13

When the Docker daemon can't be reached, the provider's unavailability error now names the fix ("start Docker", or "start Docker on <host>" for a remote daemon), so `mngr list` and clients such as Imbue Studio can tell the user what to do.

## 2026-11-09

Test-only (MIND-182): `test_ratchets.py` declares `pytest.mark.ratchet_scan(_DIR)` in place of the unused `xdist_group` marker, so this project's ratchet tests load their file scan during pytest setup instead of inside the first ratchet test's 10s timeout.

## 2026-11-08

A host container's entrypoint, once the host is provisioned, now also runs the image's start hook, `/usr/local/bin/mngr-container-start-hook`, detached, after it restarts sshd on every container (re)start, when the image ships an executable one. An image relaunches whatever else it needs there after a restart docker made on its own.

## 2026-11-02

MIND-301: Context managers annotate their return type as `Generator[X, None, None]` rather than `Iterator[X]`, which ty 0.0.87 deprecates for `@contextmanager`. Type-checker-only; behavior is unchanged.

## 2026-10-17

The docker provider publishes the ports declared with `mngr create --publish <port>[/<protocol>]` (`specs/published-ports/spec.md`): each declaration becomes a `docker run -p` spec beside the one for sshd, bound where sshd is bound (`127.0.0.1` for a local daemon, every interface of the daemon host for a remote one, or `ssh_bind_address` when set).
The host port Docker picks is read back from the container's port bindings after every start and recorded on the host, so `mngr list --format json` reports it under `host.published_endpoints` for running and stopped hosts; Docker picks a fresh dynamic host port on each start, except that a guest port declared for both `tcp` and `udp` gets one chosen host port number on a local daemon that is kept across starts.
The declarations are kept in the host record and replayed on a snapshot restore, which reports the restored container's fresh ports.
Declaring port 22 is refused, since the provider publishes sshd there itself.

## 2026-10-29

Adds the repo-wide `test_prevent_httpx_import` ratchet, synced into every project's `test_ratchets.py`. It counts `import httpx` / `from httpx` statements, since the repo's HTTP clients now use `httpx2`; `httpx` is kept only where a third-party SDK built on it raises its errors.

Refreshed a comment naming the `Release Tests` workflow, which is called `mngr Release Tests`.

## 2026-10-27

The warning logged when a container's live SSH port cannot be read, which keeps the recorded port, now also gives the recorded port, the container's status, and the container ports it publishes.

## 2026-10-20

Configuring a host's sshd now logs, at info, the fingerprints of the keys that are about to replace the host's `authorized_keys` (the client key and any appended entries), along with the host id, provider and profile. A later key rejection can then be matched against the keys the host was last configured with.

## 2026-10-18

The docker provider reports its create steps through mngr's structured progress stream (`--format jsonl`): `docker.build` or `docker.pull`, `docker.start_container`, and `docker.wait_ssh` under the create's `creating_host` phase. The image build advances through its Dockerfile stages by parsing BuildKit's `[k/n]` stage markers in the plain build output, so a caller sees how many stages remain rather than a spinner.

## 2026-10-17

Part of the account-owned remote providers program (`specs/account-owned-providers/spec.md`).

- The per-host key layout (`keys/host_keys/<host uuid hex>/` holding `docker_ssh_key` and `host_key` with their public halves, pins in `keys/known_hosts`) is published as `DOCKER_HOST_ACCESS_MANIFEST` (`constants.py`, with the key-file names as constants), which the provider's own key dir and key paths resolve through, so the minds workspace record carries a container's access material without restating the layout; the deploy-time list of profile files kept out of images is built from the same names.

## 2026-10-13

The group headers in `test_ratchets.py` change from the banner form `# --- Code safety ---` to `# ratchet_group("Code safety")`, a marker the ratchet sync script reads. The script now also keeps every test under the group its check has in `standard_ratchet_checks.py`, and the groups in that file's order. Here that moved the `Modal images` group up to its place after `Process management`. No ratchet, recorded count, or test name changes.

## 2026-10-12

A caller's bare `--memory` start arg (`mngr create -s --memory=16g`) is now brought under the no-swap policy: the provider appends a matching `--memory-swap` when the caller sets a memory cap without a swap cap. Before, with `default_memory` configured, the caller's larger memory cap left the defaults' smaller swap cap in place and docker refused to run the container.

Docker discovery now reports each host's recorded size (`DiscoveredHost.size`) from the host records it already reads, so the `mngr observe` stream carries it.

## 2026-10-05

Adopted the new repo-wide `raw ConcurrencyGroup.start_new_thread calls` ratchet (`test_prevent_raw_start_new_thread`). It flags production code that calls `ConcurrencyGroup.start_new_thread` directly instead of `start_mngr_thread`, the mngr helper that destroys the thread's gevent Hub when its target returns. No production code change in this project.

## 2026-10-02

The docker provider is now its own plugin, `imbue-mngr-docker`, split out of the core `imbue-mngr` package.

- `mngr create @.docker`, `mngr docker resize`, `mngr help docker_usage`, and the `[providers.docker]` settings are unchanged, but they need the plugin installed: `uv tool install imbue-mngr --with imbue-mngr-docker`, or `mngr plugin add imbue-mngr-docker` on an existing install. The install script offers the plugin when a Docker daemon answers.

- The backend and the `mngr docker` command group register lazily, so `mngr --help`, `mngr config`, and `mngr list` no longer import the docker SDK.

- The docker-specific error classes (`DockerBuildTimeoutError`, `DockerRuntimeNotRegisteredError`, `DockerGvisorEphemeralRootfsError`, `DockerConfigValidationError`, `InvalidContainerSizeError`) moved to `imbue.mngr_docker.errors`; their names, and so the `error_class` in jsonl output, are unchanged.

- Test support: the docker CLI and SDK resource guards, and the session-end sweep of leaked test containers, are declared through the plugin's own `resource_guards` entry point, so every pytest session in which the plugin is installed enforces the `docker` / `docker_sdk` marks and sweeps leaked containers.
