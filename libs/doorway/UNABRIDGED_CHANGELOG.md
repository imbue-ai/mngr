# Unabridged Changelog - doorway

Full, unedited changelog entries for the `doorway` project, consolidated nightly from individual files in `libs/doorway/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-23

`released-inputs.json` records doorway 0.1.6 as released, built by `doorway-release.yml` run 51432910910 at `db3d2ecddc`. From here the doorway's tests refuse a checkout that names 0.1.6 and reads anything else: the next change to the doorway raises its version.

## 2026-12-21

Docs: the README says how much memory a machine keeps back from the workspace's container now that a machine in the user's own AWS, GCP or Azure account keeps back one sixteenth of its memory where that is more than 1024 MiB.

## 2026-12-20

The doorway's package carries latchkey-curl-shims v0.9.0 (was v0.8.1). Its `curl-impersonate` (still upstream v2.3.3, curl 8.23.0) carries curl 8.24.0's fixes for the nine published vulnerabilities in code it compiles, and its curl router updates `serde_json` past three published advisories. The doorway is version 0.1.6, which carries the change: 0.1.5 is released, and a released version is never replaced.

## 2026-12-14

- A machine's gateway reads request bodies of up to 64 MiB (was 32 MiB), and still answers a larger one a 413. The unit's memory limit stays at 384 MiB. The doorway is version 0.1.5, which carries the change: 0.1.4 is released, and keeps 32 MiB. Nothing is released by this change.

- The limit follows from a measurement on a machine with latchkey 3.33.2, which streams a request's body into curl: a body with a stated length costs the doorway about one and a half times its size and a chunked one about twice, where both cost 3 to 4 times. The README's "The machine's package" has the figures.

`released-inputs.json` records doorway 0.1.5 as released, built by `doorway-release.yml` run 49483612236 at `d44c12365b`. From here the doorway's tests refuse a checkout that names 0.1.5 and reads anything else: the next change to the doorway raises its version.

## 2026-12-14

- The doorway is version 0.1.4, which loads latchkey 3.33.2 as its library, with detent 1.20.2. Nothing is released by this change.

- Latchkey 3.33.2 streams a request's body into curl, and the README's account of a machine's memory says so. The figures there are still the ones measured with 3.33.1, and a machine's request body limit stays at 32 MiB.

- Its copy of the service catalog, and the catalog case of the operation vectors, follow the one generated from detent 1.20.2: the descriptions of three Granola permissions now mention search.

`released-inputs.json` records doorway 0.1.4 as released, built by `doorway-release.yml` run 49330717897 at `63685129d2`. From here the doorway's tests refuse a checkout that names 0.1.4 and reads anything else: the next change to the doorway raises its version.

## 2026-12-13

`released-inputs.json` records doorway 0.1.3 as released, built by `doorway-release.yml` run 49184007201 at `66cebe9f90`. From here the doorway's tests refuse a checkout that names 0.1.3 and reads anything else: the next change to the doorway raises its version.

## 2026-12-12

- A machine's gateway reads request bodies of up to 32 MiB (was 16 MiB), and still answers a larger one a 413. The unit's memory limit stays at 384 MiB. Doorway 0.1.3 carries the change.

- The limit follows from a new measurement on a machine with latchkey 3.33.1, which streams responses and copies a request's body less: a request costs the doorway 3 to 4 times its body (was 10 to 12), and a response nothing that grows with its size, so a 2 GB download peaks near 85 MiB where a 200 MiB one had the doorway killed. The README's "The machine's package" has the figures.

- The doorway's tests hold it to a response that reaches an agent while the service is still sending it, and to a transfer that fails partway ending as a cut connection.

## 2026-12-11

- The doorway is version 0.1.3, which loads latchkey 3.33.1 as its library, with detent 1.20.0. Nothing is released by this change.

- A machine's doorway hides latchkey's built-in `google-chat` service as well as `notion` in the `config.json` it keeps. The operation vectors' configs hide both.

## 2026-12-10

- The doorway is version 0.1.2: the version that carries latchkey 3.32.0 and detent 1.19.0, which `main` had moved to under the released number 0.1.1. Nothing is released by this change.

- The doorway's version is held to what was released. `released-inputs.json` records, for each released version (0.1.0 and 0.1.1 so far), a digest of everything its release build read, and the doorway's tests fail, with a sentence that says to raise `version`, while `package.json` names a recorded version and the checkout reads anything else. A version with no record is not released yet and may hold anything, so the first change after a release raises the version and later changes ride on it until the next release.

- `node scripts/print-released-inputs.mjs` prints the line that records a checkout as a release, which the release workflow prints for the promotion pull request to commit.

`released-inputs.json` records doorway 0.1.2 as released, built by `doorway-release.yml` run 48651002783 at `ed5b6f2d64`. From here the doorway's tests refuse a checkout that names 0.1.2 and reads anything else: the next change to the doorway raises its version.

## 2026-12-09

- The doorway loads latchkey 3.32.0 as its library, with detent 1.19.0.

## 2026-12-08

`scripts/build-package.mjs` takes `--with-program` beside `--no-packages`: it builds the doorway as well as the installer alone, which is what Imbue Studio started from a checkout needs against an env whose machines install a released doorway. A build that builds the doorway records what it read in `dist/inputs.sha256`, and with `--if-stale` the doorway is built again only once that has moved.

## 2026-12-07

The doorway's package carries latchkey-curl-shims v0.8.1 (was v0.7.1). Its curl router reads the config file latchkey hands curl (`curl --config /dev/fd/3`), so a request marked `X-Imbue-Impersonate` gets Chrome impersonation and a desktop route is followed, where v0.7.1 sent every request to the system curl. Its `curl-impersonate` is built from upstream v2.3.3 (curl 8.23.0, brotli 1.2.1), which fixes published vulnerabilities in the bundled libraries.

The doorway's version is 0.1.1, the release that carries latchkey-curl-shims v0.8.1 to machines that run the doorway.

## 2026-12-06

The installer writes a machine the address of the repository it follows, and the two are no longer one host: `release` stays at `https://apt.imbuepackages.com/doorway/release`, and `dev` is at `https://doorway-dev-repository.imbue-backups-dev.workers.dev/doorway/dev`, in the dev tier's Cloudflare account. A development machine that already holds a sources entry keeps the address in it.

The release repository's keyring, which the doorway's package and its installer carry, is the one the key ceremony made on 2026-12-07: a primary key that only certifies and two signing subkeys with no expiry, the one in use and a standby. It takes the place of the provisional key's, so the doorway's first release is built and signed under the key machines of staging and production are to trust.

- A machine's update of its doorway now holds its waits to less than the ten minutes the workspace's update waits for it. A run has five minutes from its start to have everything ready for the doorway's own install, and each read and download is ended when that time is up, the three that had no limit included: the read of the doorway's index and the downloads of the doorway's package and of the one to go back to. Such a run ends as `FAILED` with the doorway as it was, with `REPOSITORY_NOT_REACHED` where the doorway's index or one of its packages was being fetched and `INSTALL_FAILED` otherwise.

- The doorway's install waits for dpkg's lock until seven minutes after the run's start, where each install of a run waited two minutes whenever it came, and the install that puts the previous package back always waits at least thirty seconds.

- The installer ends each read of a machine's package lists after two minutes. A read of the doorway's repository that was ended is taken as one that did not reach it: an install from the repository fails with `REPOSITORY_NOT_READ`, and any other run keeps the entry it wrote.

A machine's doorway is held to a share of the memory the machine keeps outside its workspace's container, so one large transfer through its gateway can no longer starve the rest of the machine.

- The package's unit sets `MemoryMax=384M` (with no swap): past it the kernel kills the doorway alone and systemd starts it again within seconds. It also sets `OOMScoreAdjust=1000`, so that if the machine runs out of memory anyway the doorway is killed ahead of the workspace's sandbox.

- A machine's gateway reads request bodies of at most 16 MiB, down from 512 MiB, and answers a larger one a 413, so a git push through the gateway whose packfile is larger fails on a machine. The gateway uses 10 to 12 times a request body's size while it handles it, so a larger one would have the doorway killed at the limit. A response costs twice its size and has no limit of its own: a download of more than about 150 MiB through the gateway ends with the doorway restarted. The doorway of the user's computer keeps 512 MiB.

- A request the machine sends to several of the user's desktops at once (`X-Latchkey-Device: *`, or a list that names more than one) may carry at most 1 MiB, and so may each desktop's response: a longer request is answered a 413 and reaches no desktop, and a desktop that answers more is an entry with an `error`. A request for one desktop is streamed as before and has no limit.

- A machine's update of its doorway, and the installer's first install of one, now give the doorway what it depends on from the machine's own sources before the doorway is installed: apt installs what the machine lacks and upgrades what is too old (`apt-get satisfy`). The update does so before it downloads the doorway's package, which it now downloads after it has kept the package to go back to: apt resolves what a package depends on before it downloads it. A release may therefore add a dependency or need a newer version of one, where such an update failed as `INSTALL_FAILED` before.

- A plan that would remove the machine's container runtime, its SSH server or its kernel is refused. That, sources that do not offer what the doorway depends on, and a dependency that cannot be downloaded or installed end an update as `FAILED` with `INSTALL_FAILED`, with the doorway as it was.

- The README says what a release may depend on, and a test holds the package's relations to no upper bound.

## 2026-12-05

- The updater and the installer read the doorway's apt indexes into a lists directory of their own, `/var/lib/imbue-doorway/apt-lists`, and refuse an index whose `Suite:` is not the suite the sources entry names, as `REPOSITORY_REFUSED` in the updater and as the repository-not-read outcome in the installer, before anything is downloaded.

- The installer takes `_dw_version`: with a release version it installs exactly `imbue-doorway=<version>` from the entry's suite, and prints `MNGR_LATCHKEY_OUTCOME=VERSION_NOT_LISTED` without installing when the index does not list it. A version together with a local package is refused.

- `scripts/build-package.mjs --no-packages` builds the installer alone, without the doorway's own build, and such a build counts as current until the installer's inputs change.

The doorway's copy of the `minds-workspaces-update` permission's description lists the workspace's timezone beside its color and account association, as the plugin's catalog does.

## 2026-12-04

- A new owner operation, `requests/grant-limited`, grants a permission request for a third-party service for a number of requests. It takes `{"request_id", "grant", "use_limit"}`, gives the request the verdict `GRANTED`, and keeps the grant beside the policy (`limited_grants.json`) without changing the policy's rules. The signed listener carries it, and a doorway names it in its status as `requests.grant-limited`.

- The gateway looks at those grants only for a request its caller's policy refused. A request one of a grant's chosen permissions covers is let through and takes one of its uses, a request the scope's implicit permissions cover is let through without taking one, whether or not a chosen permission covers it too, and a grant with no use left is removed. A use is taken before the request is sent, so a failed request and a dry run each take one.

- The snapshot answers these grants as `limited_grants`, each with the uses it has left, apart from the policy's own `grants`. `policy/revoke` and `credentials/clear` remove an account's grants of this kind with its others.

- The doorway depends on `@imbue-ai/detent` directly, pinned to the version latchkey ships, to read such a grant the way a policy's rule is read.

## 2026-12-02

- The doorway loads latchkey 3.30.1 as its library, and its copy of the service catalog follows detent 1.18.1.

- `@imbue-ai/detent` is exempt from the 14-day minimum release age, as it is in the app: a latchkey release can require a detent published the same day.

A machine updates its own doorway when its workspace's update asks it to, from an apt repository Imbue signs (`specs/web-desktop-consolidation/phase_10_machine_update.md`).

- The machine's package carries everything the doorway runs and downloads nothing when it is installed: Node.js at one exact version, latchkey and the HPKE packages with what they depend on as `pnpm-lock.yaml` fixes them, the latchkey plugins at their pinned commits, and the two `curl` programs. It is built for `amd64` and for `arm64`, and is about 54 MB. The build has two stages, one that fetches what `package/pins.json` names into a cache, each download checked against its digest, and one that assembles a package from the cache and reaches no network (`--offline`). `pins.json` no longer names latchkey, which `package.json` and the lockfile decide.

- A package's version is the doorway's own for a release (`pnpm run package --release` writes `X.Y.Z`, and refuses uncommitted changes under `libs/doorway`), and `X.Y.Z~dev.<commit time>.<hash>` otherwise, which dpkg sorts before the release and after every earlier build of it. `--arch` names the architectures, `amd64` when left out, and `--no-packages` writes the installer and the manifest alone.

- `install.sh` takes the place of the bootstrap script. Whoever sends it names a repository (`release` or `dev`), a channel (`stable`, `beta` or `alpha`) and, to install a package it uploaded, that package's path and version. It writes the repository's key and its sources entry where the machine holds none, takes both back where apt cannot read the repository through them (such an entry would fail the machine's every `apt-get update`), installs from the repository on a machine that holds no doorway able to update itself, and leaves any other machine's version alone unless it was handed a package. `manifest.json` names the installer and the packages that were built beside it.

- The package's `preinst` refuses a policy in a format later than its doorway knows, which the bootstrap script checked before. An install it lets through is followed by a restart of the doorway whatever version was last started, so a package that is put back never leaves a doorway of the other version's files running.

- A machine's doorway takes two requests on its agent side, behind the gateway's password as every agent request is: `POST /machine/update`, with a channel and a version, starts an update to that version, and `GET /machine/update` answers the version installed and how the last update ended, with the end of its log. Any agent in the workspace may send them, and the workspace's own update does, before it changes anything in the workspace. The machine installs only a release the repository's signed index lists that is newer than the one it runs. A start may be sent twice, and one for another version while one is being installed is refused (409), which takes that run up again where it had stalled. A machine's policy is given the permission for the path, `latchkey-self-machine-update`.

- One owner operation, `update`, answers the same on the owner socket and through the signed listener. The owner side starts no update. The status gains `package_version`.

- The doorway installs nothing itself. It writes what is wanted to a file and starts one fixed systemd unit with `systemctl`, which is the one process its own source starts. The package's updater (`/usr/lib/imbue-doorway/libexec/update`, a shell script) runs apt in that unit: it reads the channel's index, installs the version asked for, waits for the new doorway to say it is up and serving as the old one was, and reinstalls the previous package when it does not. A run that a reboot cut short is taken up at the next boot. A machine reads its repository only when it is asked for a version.

- A machine's doorway writes one line about itself to `/run/imbue-doorway/health`, which is how the updater learns a new doorway came up. New variables the machine role requires, which the unit sets: `DOORWAY_UPDATE_STATE_DIRECTORY`, `DOORWAY_UPDATE_REQUEST_DIRECTORY`, `DOORWAY_HEALTH_FILE` and `DOORWAY_SYSTEMCTL_PATH`.

- The public keys of the two repositories are in `package/keys/`. The package ships the release one, and the installer carries both.

A machine's doorway serves two more operations, `browser-state.export` and `browser-state.import`, which hand the browser a sign-in from the web left on the machine out to the next sign-in and take it back, and record whether the machine's owner keeps one. The doorway of the user's computer serves neither.

- A state is handed out at up to 2 MiB, trimmed of expired cookies and then of what the largest origins stored, and taken back at up to 4 MiB. A state that cannot be read is refused with the new code `BROWSER_STATE_UNREADABLE`.

- An operation may name its own body limit, which only `browser-state.import` does (6 MiB).

- The signed listener reads a body above 256 KiB, up to 8 MiB, only after it has checked the owner's signature over the request's headers and claimed its nonce, one such request at a time.

- Above 64 KiB an envelope is padded to the next multiple of 64 KiB instead of by doubling.

Added the doorway: one program that runs the latchkey gateway inside its own process, in place of the `latchkey gateway` process, its extension files and a machine's five shell commands. It is built on what latchkey 3.27.0 exports for embedding (`createEmbeddedGateway` and `runCli`), and depends on that release from the registry.

- On the user's computer (`doorway desktop`) it serves agents what the desktop's gateway serves, and its owner side on a socket file only the user can open, which asks no credential of a caller.

- On a workspace's machine (`doorway machine`) it serves agents on the docker bridge address and its owner side on a socket only root can open, answers the five documents a desktop sends, rebuilds its gateway without restarting, and creates the key of a machine that holds neither a key nor a credential store. A read and an apply answer the fingerprint of the machine's policy, and an apply made from another policy applies nothing (`POLICY_CHANGED`), as with the gateway's package.

- `GET /doorway/v1/status` answers the doorway's and latchkey's versions, its role, the machine's generation, whether agents are being served and why not, and the state of the credential store and of each plugin.

- A plugin latchkey cannot load is set aside and reported, and the doorway serves without it.

- `pnpm package` builds the machine's package, `imbue-doorway`, with the script that installs it. The package conflicts with `mngr-latchkey`, installs the latchkey it pins from the registry, runs the doorway under systemd, and records generation 2 on the machine.

- The script installs only on a machine marked as generation 2, and never over a policy in a format the package's doorway does not know: when the machine's `permissions-format-version` stamp is later than the build's `known_policy_format` (1, named in the manifest), it installs nothing and answers as on a machine of a newer generation, so the desktop leaves the machine alone.

The doorway serves the owner's operations, on a machine and on the user's own computer and a machine keeps the permission requests of its agents (`specs/web-desktop-consolidation/phase_8_owner_operations.md`, steps 8a and 8b).

- New routes on the owner side, under `/doorway/v1/`: `snapshot` and `catalog` (what the machine holds, without any credential, and what its latchkey and plugins support), `credentials/add`, `credentials/clear` and `credentials/check`, `services/register` and `services/remove`, `policy/grant`, `policy/toggle` and `policy/revoke`, and on a machine `devices/announce` and `devices`. Each change is carried out whole on the machine, one at a time, answers the snapshot it left, and may be delivered twice without harm.

- The status names the operations a doorway serves (`operations`) and the version of its catalog (`catalog_version`).

- A refusal is `{code, error, detail}`, with a fixed set of codes, on every owner route.

- On the user's own computer a request names the workspace's host in the header `X-Doorway-Host`, and the doorway is told where each host's policy is by a new required variable, `DOORWAY_HOSTS_DIRECTORY`.

- The answer to the `read-state` document gains an `OPERATIONS` line, by which a desktop knows which state the machine changes itself.

- The package carries the catalog of services and of the pinned plugins' services (`dist/data/`), held identical to the copies in `libs/mngr_latchkey` by a test there.

- A machine's policy is format 2: it holds the grants for third-party services, and no grant for a computer's own features. A format 1 policy is migrated when the doorway starts, and the grants it drops are kept beside it and answered by the snapshot as `grants_before_split`, from which each computer takes its own.

- New `policy/route` (which connected computer a service's calls leave through, or none), `requests` (the pending requests and the verdicts of the last 24 hours) and `requests/resolve` (a verdict, and with an approval the grant, written in one step; the same verdict sent again succeeds, and the other verdict is then refused with `REQUEST_RESOLVED`).

- An agent's request is filed with, kept by and withdrawn at the machine's doorway, with no computer connected. A machine answers an agent's read of its own policy (`GET /permissions/self`) itself, and forwards the one that names a computer to that computer, which answers what it shares. The doorway tells each connected desktop that the requests changed (`POST /permission-requests/changed` through its tunnel), and an owner can follow the changes on `GET /doorway/v1/requests/follow`.

- A machine's doorway writes what the package keeps in latchkey's `config.json` when it starts (the built-in service it hides, the registrations of its additional services), since no desktop sends it a config.

- A machine whose policy is format 2 does not answer the policy in the `read-state` document, only its stamp and its fingerprint, so a desktop build from before format 2 cannot take it for the policy its own gateway enforces.

- A machine's doorway refuses a pushed policy, rules file, credential, clearing of a credential or config (`apply-state`). It still takes its gateway's password, its key and its listen address, and, for a machine that lost its key, a new key with the removal of the store nobody can open.

- The doorway of the user's own computer tries its agent listener's address again when another program holds it.

The doorway serves the web client, over the signed path (`specs/web-desktop-consolidation/phase_9_signed_path.md`).

- The doorway has a third listener, the signed listener, in both of its roles: the one way a web client's tab reaches a workspace's doorway. It serves `GET /doorway/v1/signed/key` and `POST /doorway/v1/signed` and nothing else. Every request is signed by the workspace's owner as `docs/signature_profile.md` says and verified before anything of it is acted on, and every answer a client acts on is signed and bound to the request it answers. The profile's cases are in `tests/vectors/signing/`, where the front end's tests read them too.

- A request to `POST /doorway/v1/signed` is one owner operation, its method and path included, padded to a fixed size and sealed to a key the doorway makes when it starts (HPKE: DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, AES-256-GCM). The operation is carried out by the code that serves the owner socket, and its status and answer come back in an envelope only that request's sender can open. The listener carries `status`, `snapshot`, `catalog` and the `credentials`, `services`, `policy` and `requests` operations, and answers a 404 inside the envelope for anything else.

- On a machine the listener binds the address the agent listener binds, on port 1990, while the workspace has web access. Requests are held to root's `authorized_keys`, of which only a plain `ssh-ed25519` line with no options counts, and answers are signed with an answer key of the doorway's own: an Ed25519 key it creates on its first start, never writes over, and reads each time. New required variables: `DOORWAY_SIGNED_LISTEN_PORT`, `DOORWAY_AUTHORIZED_KEYS_PATH`, `DOORWAY_ANSWER_KEY_PATH`.

- On the user's computer one listener serves every local workspace, when the doorway is started with `DOORWAY_SIGNED_LISTEN_PORT` and `DOORWAY_ANSWER_KEY_PATH`. The audience of a request names the host, each host's web access and owner keys are in `web_access.json` in its directory, and answers are signed with a key the doorway creates at that path on its first start.

- Two owner operations, on the owner socket alone: `machine.web-access` says whether a workspace has web access, which opens and closes the listener for it, and `machine.gateway-password` gives a machine that holds none its gateway's password and refuses with `PASSWORD_ALREADY_SET` when it holds another.

- The status's `signed_listener` holds `state`, `reason`, `host_id` and `answer_key`, the public half of the doorway's answer key as an `ssh-ed25519` line.

- The machine's package starts the doorway with the three new variables, keeps the answer key in the machine's latchkey directory (`doorway_answer_key`), so that it is kept wherever the credential store is kept and a purge leaves it, accepts port 1990 from the docker bridge as it accepts 1989 and drops it from anywhere else but the machine itself, and installs `@hpke/core`, `@hpke/dhkem-x25519` and `@hpke/common` beside latchkey at the exact versions `package.json` names. The workspace refuses a release younger than 14 days, as the app's workspaces do.

- A host's or a device's id is at most 128 characters: a longer one is refused as one that is no id. One too long to name a file was answered with a 500.

- The machine's updater runs apt with no terminal for dpkg (`Dpkg::Use-Pty=0`). On one, dpkg drew "(Reading database ... N%" again for every few percent, which filled the end of the update's log, where the reason for an update that did not apply is read from.

An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is what the entries of phases 9, 10 and 11 in this directory describe, and where the branches meet:

- A machine's doorway serves the two `browser-state` operations of phase 11 beside the three `update` operations of phase 10, and its signed listener carries both groups. The doorway of the user's own computer serves neither.

- The signed listener holds the answer key it read before an operation across the operation, as phase 9 has it, on the path phase 11 gave a request with a large body.

- `pnpm run build` writes the build beside `dist/` and moves it into place whole, where it deleted `dist/` first: a doorway started from the checkout while a build ran found no program.

- `node scripts/build-package.mjs` builds the doorway and its package and records a digest of what they read (`dist-package/inputs.sha256`). With `--if-stale` it builds nothing while that digest is still the checkout's. `pnpm run package` on its own removes the digest, so the build after it is never skipped.
