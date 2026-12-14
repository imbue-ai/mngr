# mngr_imbue_cloud

Provider backend plugin and CLI for Imbue Cloud, the imbue-team-hosted leasing service for pre-provisioned pool hosts. All functionality is reachable through `mngr` commands: auth, account plans/quotas, host leasing, LiteLLM virtual keys, R2 buckets, and workspace shares.

## Configuration

Each signed-in account is its own provider instance entry in `~/.mngr/config.toml`:

```toml
[providers.imbue_cloud_alice]
backend = "imbue_cloud"
account = "alice@imbue.com"
# connector_url is optional; when unset, the env var below is used.
```

There is no baked-in default connector URL: it comes from the per-instance `connector_url` field, or, when that is unset, the `MNGR__PROVIDERS__IMBUE_CLOUD__CONNECTOR_URL` environment variable. If neither is set, the provider raises.

On tiers with a dedicated browser accounts origin (e.g. production's accounts.imbue.com), `auth login` opens the hosted login page there instead of on the connector host: pass `--accounts-url` or set the `MNGR__PROVIDERS__IMBUE_CLOUD__ACCOUNTS_URL` environment variable (the Imbue Studio desktop client sets it automatically from its `client.toml`). When neither is set, the login page opens on the connector host itself, which is correct on dev/CI tiers.

## Sign in

```bash
# Browser-based (the primary path): opens the hosted accounts page --
# email/password, sign-up, or Continue with Google -- and hands the session
# back to this machine via a localhost loopback + PKCE code exchange.
mngr imbue_cloud auth login

# Headless (tests, SSH sessions): email + password straight to the connector.
mngr imbue_cloud auth signin --account alice@imbue.com
```

`auth login` requires a connector that serves the hosted accounts pages. Against an older connector (e.g. a stale dev/CI env) it fails immediately with an actionable error -- redeploy the env (Imbue-internal: `minds-admin env deploy`), or fall back to `auth signin`.

Account **creation** from the CLI (`mngr imbue_cloud auth signup`) works only on dev/CI tiers: production and staging refuse it (status `SIGNUP_DISABLED`) so every new account goes through the browser flow (`auth login`), which carries the bot-mitigation gate. Signing in headlessly to an existing account works on every tier.

An account is signed in on this machine only once its email is verified: none of the three commands saves a session for an unverified account. The verification email goes out at signup; click its link (check the spam folder too), then sign in.

- `auth login`: the hosted page keeps an unverified account on its check-inbox page until the link is clicked, and only then hands the sign-in back. If an unverified account is handed back anyway (a connector that predates that page, or one that refuses the code exchange for it), the callback page shows a verification reminder that links to the hosted account page, where the email can be sent again, and the command fails with `ImbueCloudEmailNotVerifiedError`. On success its JSON output carries `active_workspace_count`: how many active workspaces the hosted page said the account has, or null when it did not say.
- `auth signin`: once the connector accepts the password, the command asks it whether the email is verified. For an unverified account it revokes the session the sign-in just created, saves nothing, and fails with `ImbueCloudEmailNotVerifiedError`. If the check itself cannot be made, the command fails with the check's own error instead, and likewise saves nothing.
- `auth signup`: makes the same check. A new account is normally unverified, so the command exits 0 with `"is_signed_in": false` and a message saying to click the emailed link and then run `auth signin`. It saves a session, and reports `"is_signed_in": true`, only for an account that is already verified (one created with a signup code, or by an operator as verified).

`ImbueCloudEmailNotVerifiedError` is a JSON body on stderr with `"error_class": "ImbueCloudEmailNotVerifiedError"`, `"code": "email_not_verified"`, and the `email`. The connector answers with the same error if an unverified account ever reaches one of the actions that need a verified email (creating a remote workspace, opening a workspace that was shared with you, switching to the ally plan, inviting someone to a workspace, and emailing yourself a Mobile Access Link).

`mngr imbue_cloud auth is-verified` reports the verification state of a saved session, and `mngr imbue_cloud auth resend-verification` sends the link again (rate-limited server-side; its JSON output's `already_verified` says nothing was sent because the address needs no link). Both need a saved session, which only an account with a verified email has, so there is normally nothing left for them to report or send.

A session the connector will no longer refresh (expired, revoked, or missing) fails every authenticated command with `error_class: ImbueCloudSessionExpiredError` and `code: session_expired` in the JSON error body; the account has to sign in again. Provider discovery raises the same error, so `mngr create --format jsonl` names it in its error event's `cause_error_classes`.

`mngr imbue_cloud auth signout` revokes only this machine's session; pass `--all-devices` to revoke every session for the account (other machines and the browser).

`mngr imbue_cloud auth refresh-identity` brings a saved session's display name and profile picture up to date: a session takes both at sign-in, so a change made to the profile since then reaches this machine only through this command. It reads the account's identity record from the connector and saves the session again only when either differs, which `is_changed` in its JSON output reports beside `user_id`, `email`, `display_name` and `profile_picture_url`. The tokens, the email and the active account are left as they are.

## Account plans and quotas

Every account has a plan whose quotas cap resource use: remote workspaces, buckets, total bucket storage, monthly LLM spend, synced workspaces, and shared workspaces. New accounts pick "free" (one remote workspace) or "explorer" (two remote workspaces, in exchange for sharing product data from those workspaces with Imbue) at signup; an account with no recorded choice defaults to "free". "Ally" grants higher limits and requires a paid-listed email. While Imbue Cloud has the signup-code waitlist on, an account created without a signup code lands on "guest", which holds zero of everything until the signup code's link from its invitation email is opened (the connector answers such accounts' create, share, and plan-switch requests with a guest refusal message). The connector enforces quotas at grant time and returns a structured 403 (`quota_exceeded`, with the entitlement name, limit, and current usage) when a cap is hit.

```bash
# Show the plan, entitlement values, and live usage.
mngr imbue_cloud account show

# Switch plans (re-selecting the current plan is a no-op; switching to
# "ally" errors with the reason unless the email is paid-listed).
mngr imbue_cloud account set-plan ally
```

Operator-side account management (plan resets, quota bumps, on-demand storage sweeps) lives in Imbue's internal operator CLI, not in this plugin.

## Create an agent on a leased host

Use the standard `mngr create` pipeline -- the provider leases a pool host and bootstraps it, and the rest of create adopts the pool's pre-baked agent under your chosen name:

```bash
mngr create my-agent@my-host.imbue_cloud_alice --new-host \
    -b repo_url=https://github.com/imbue-ai/default-workspace-template \
    -b repo_branch_or_tag=v1.2.3
```

The recognized build args (`repo_url`, `repo_branch_or_tag`, `cpus`, `memory_gb`, `gpu_count`) select which pool host to lease. One hard requirement rides alongside them: `-b region=<label>` (only lease in that lease region, e.g. `US-EAST-VA`); when no matching host is available the create fails with a clear no-capacity error instead of relaxing it. Any other `-b` entry (e.g. `--file=Dockerfile`, `.`) is forwarded as a build arg to the slow-path container rebuild.

## Fast path vs. slow path (`fast_mode`)

`mngr create` against imbue_cloud can land on a pool host two ways, selected by `-b fast_mode=<require|prevent>`:

- **`fast_mode=require`** (fast path) -- lease a pool host that exactly matches and adopt its pre-baked agent. Almost no client-side setup is needed. If no exact match is available, this raises `FastPathUnavailableError` rather than falling back.
- **`fast_mode=prevent`** (slow path, the **default**) -- lease any adequately-sized available host, rebuild its container from your `Dockerfile`, and do full client-side setup, as if it were a fresh host.

The slow path needs a usable build context: run `mngr create` from (or `--project` at) a default-workspace-template checkout whose `imbue_cloud` create template supplies the Dockerfile build args. The logs state which path was taken (`FAST PATH` vs `SLOW PATH`).

The files a create names with `--upload-file LOCAL:REMOTE` (or `LOCAL:REMOTE:MODE`, to write one with a mode such as `0600`) reach the host on both paths, before the create starts the agent. The slow path uploads them with the rest of mngr's provisioning. The fast path skips that provisioning, since the pool host was provisioned when it was baked, and writes the create's own uploads itself while it adopts the pre-baked agent.

If a step fails after a successful lease, the lease is released back to the pool before the error propagates. When the pool is empty, even the slow-path lease returns `ImbueCloudLeaseUnavailableError`.

Imbue Studio drives this automatically: it tries `fast_mode=require` first and, on `FastPathUnavailableError`, retries with `fast_mode=prevent`.

## Destroy / delete / stop

- `mngr destroy <agent>` is **terminal**: it wipes the workspace and its data, then releases the lease back to the pool. The user's data is gone before the lease is released.
- `mngr delete <agent>` (or `mngr imbue_cloud hosts release <host-db-id>`) runs the same flow; it's the path mngr's GC takes after the destroyed-host grace period. Safe to re-run on an already-released lease.
- `mngr stop <agent> --stop-host` is the "resume later" path (plain `mngr stop <agent>` only stops the agent process inside the container and leaves the machine running): it gracefully stops the container, halts the slice VM, and uploads the VM's disks (encrypted) to the tier's storage bucket -- the workspace shows as stopping while the upload runs and reports stopped once it verifies; the halted local VM (and its bare-metal slot) is kept through the local-retention window for a fast restart in place, then reaped. `mngr start <agent>` brings the same workspace back: near-instantly on its origin box within the window, or restored onto any same-region box with a free slot after it (the client re-resolves the new coordinates automatically). Against a connector without the workspace-lifecycle endpoints, stop falls back to the old container-only behavior.

## Machine sizing

A remote workspace runs in a **machine** (the sized slice VM; its mngr host id is stable
across stop/start). A machine's size has two independent factors:

- **Units** -- the single compute knob: 1 unit = 1GiB of machine RAM, with vCPUs and
  fair-share bandwidth scaling proportionally. Allowed sizes are any multiple of 8 units
  from 8 to 128; every new workspace starts at the default 8 units. The connector is what
  holds a resize to that set: `machines resize` sends the size as given and prints the
  connector's own refusal for one it does not offer.
- **Disk** -- grow-only: the data disk is sized once at creation (3.5GiB per unit, so
  28GB at the default size) and can be grown independently afterwards. It never shrinks.

Resizing is **record-then-restart**: the resize stamps the desired size on the connector
and nothing changes until the machine's next restart (stop it and start it again, or use
the desktop client's restart), which applies the size in place when the machine's box has
room, or restores it onto a box that does -- transparently, the workspace's content and
address contract are unchanged.

```bash
# Show every machine's current/target sizes and whether a restart is pending.
mngr imbue_cloud machines show

# Or just one (by mngr host id, connector row id, or friendly name).
mngr imbue_cloud machines show my-workspace

# Record a resize (applied at the next restart). Units may go up or down;
# disk only grows.
mngr imbue_cloud machines resize my-workspace --units 16
mngr imbue_cloud machines resize my-workspace --disk-gb 56
```

The current recorded size is also what `mngr list` reports for the machine's host, running
or stopped: `host.resource.memory_gb` (units) and `host.resource.disk_gb`. The vCPU count in
`host.resource.cpu.count` is the one recorded when the machine was created and does not follow
a resize (the connector does not re-report it). A pending target only shows in `machines show`.

Units and disk are metered by two plan quotas: `max_active_machine_units` caps the units
summed across your running machines, and `max_total_machine_disk_gb` caps data-disk GB
across running + stopped machines. Both return the standard structured 403
(`quota_exceeded`) when a resize, create, or start would exceed them. A size the fleet
cannot place right now fails the start gracefully: the machine lands back on stopped with
a clear "try a smaller size or try again later" error and nothing is lost.

## Adoption and key rotation (slices)

A freshly-leased slice's SSH trust material is bake-time: its sshd host keys
were generated by the operator tooling (and recorded by the connector), and the
carve's cloud-init writes no root `authorized_keys` at all: the VM root and the
container trust the tier's SSH certificate authority instead, installed by that
cloud-init and by the container setup,
and management access presents a short-lived CA-signed certificate. On
lease -- and on the first connect for a host leased earlier -- the client
**adopts** the slice: it rotates both endpoints' sshd host keys to fresh
user-generated keys (pinned user-origin in the host-key store, which bootstrap
material can never displace), and installs an in-VM systemd reconciler that
re-asserts a root-owned desired-state `authorized_keys` and host key on every
boot. A slice's cloud-init runs exactly once, at first boot -- its instance-id
is stable and its network comes from the box's DHCP server, so a stop/start or a
restore onto another box never reruns it, and the adopted host key and
`authorized_keys` simply persist. The pins are bound to an address and port,
and a workspace comes back at fresh ports (possibly on another box) on every
restore -- one driven by this client's own `mngr start`, by an operator, by a
watchdog, by a rollback, or by another of your devices. So the client remembers
the endpoints it last wrote the host's pins at (`bound_endpoints.json` in the
per-host state dir) and, before every connection, compares them with the
endpoints the connector currently reports: when they differ, the VM pin and
the container pin are moved to the new endpoints, origins intact, with no
network round trip. A device that has no such record yet (a second device that
only synced the workspace record) seeds it from the synced pins, by port order
when the record predates a relocation (the VM port is always the lower of the
pair). The connector's bake-time keys are dropped once both endpoints are
verified. Adoption is idempotent and marker-driven:
later connects are a pure-local check, with one full re-verification per
process (plus after start/restart/rebuild), which heals drift. A served key
that matches neither the pins nor an in-flight rotation is refused, not
re-trusted -- an operator re-key requires an explicit re-adoption by the user.

Adoption happens once per host, not once per device: the client-side marker is
per-device, so before adopting, the client probes for an installed reconciler
(the fingerprint of a sibling device's adoption) and, when present, verifies
and heals instead of re-rotating the host keys out from under that device --
the synced workspace record is the channel through which the other devices
receive the adopted trust material. Both the adopt and the full-verification
paths finish by bringing the per-host client key current: an in-flight
client-key rotation is resumed, and a legacy RSA client key (from a host
leased before the Ed25519 keygen switch) is rotated to Ed25519 through the
reconciler desired state, with the retired RSA key de-authorized on both
endpoints.

```bash
# Rotate everything for one host: its per-host client key and both endpoints'
# sshd host keys (adopting the host first when needed). Run from a machine
# that leased the host.
mngr imbue_cloud hosts rotate <host-id|host-db-id|name>
```

## Published ports (slices)

A create template's `publish` / `publish__extend` entries (or `mngr create --publish <port>[/<protocol>]`) declare the guest ports the workspace's workload listens on, TCP or UDP (`specs/published-ports/spec.md`).
On Imbue Cloud the ports are fixed at the carve: the pool bake reserves one box port per distinct declared guest port beside the slice's two sshd ports (one number serves both protocols of a guest port), the box DNATs it to the VM with the declared protocol, the container publishes the guest port inside the VM on the same number, and the pool row records the result in `published_ports`.
The lease matches a create's declared ports against the row's set exactly, the way it matches the template branch: a pool host baked before published ports existed, or at a tag that declares a different set, is never leased to a create that declares them, and the create reports no capacity rather than a half-published host.
So a template that starts declaring ports needs the pool rebaked at that tag before it is promoted; a workspace that already runs on a host baked without them keeps running and reports none until a template update restores it onto a host that has them.
A restore onto another box re-picks the box ports with the sshd ports and the connector re-reports them; `mngr list --format json` shows the current ones as `host.published_endpoints`, reachable at the box's address.

## Backup repositories

Workspace backups live on the backup store (`specs/backup-store/spec.md`): one restic repository per workspace, reached over restic's REST backend with a per-repository token the connector issues. There are no per-workspace Cloudflare keys.

```bash
# Create the workspace's repository; emits the credentials (the token is shown once).
# Idempotent: an existing repository gets a fresh token and the old one stops working.
mngr imbue_cloud backup-repo create agent-<hex> --account alice@imbue.com

# List the account's repositories with their usage.
mngr imbue_cloud backup-repo list

# Fresh credentials for an existing repository.
mngr imbue_cloud backup-repo roll-token agent-<hex>

# Delete the repository and every backup in it (refused while the workspace
# record is still ACTIVE; destroy the workspace first). Prompts unless -y.
mngr imbue_cloud backup-repo destroy agent-<hex> -y

# Used bytes, the soft limit (your plan's quota), the hard limit, and the mode.
mngr imbue_cloud backup-repo usage
```

The emitted `repository_url`, `rest_username`, and `rest_password` go straight into a `restic.env` as `RESTIC_REPOSITORY`, `RESTIC_REST_USERNAME`, and `RESTIC_REST_PASSWORD`. Storage is capped by your plan: past the soft limit our clients stop backing up and prune, and past the hard limit (the soft limit plus a headroom) the store refuses data uploads with 507, while deletes always work.

## Buckets (legacy)

Buckets are the previous backup model (one R2 bucket per workspace with its own S3 key) and remain only while existing workspaces migrate to the backup store; `bucket freeze <name>` makes a bucket's key read-only once its workspace has moved. Each bucket has exactly **one** S3 key.

```bash
# Create a bucket; emits {bucket, key} where key includes the one-time secret.
mngr imbue_cloud bucket create my-backups --account alice@imbue.com

# List / inspect / destroy (destroy refuses a non-empty bucket).
mngr imbue_cloud bucket list
mngr imbue_cloud bucket info my-backups
mngr imbue_cloud bucket destroy my-backups

# Force-destroy: when the destroy is refused as non-empty, delete ALL of the
# bucket's contents (batched S3 deletes, client-side) and retry the destroy.
# The destroy is attempted first, so any other refusal (e.g. the
# active-workspace interlock below) aborts before anything is deleted.
# Prompts for confirmation unless -y. When the account is over its storage
# quota (keys downgraded to read-only), a cleanup grant temporarily restores
# write access for the deletion.
mngr imbue_cloud bucket destroy my-backups --force -y

# Get working credentials again: rolls the key's secret in place (same
# Access Key ID, fresh secret; the old secret stops working immediately).
mngr imbue_cloud bucket roll-key my-backups

# Inspect key metadata (never includes secrets).
mngr imbue_cloud bucket keys list                # all keys across buckets
mngr imbue_cloud bucket keys list my-backups     # just this bucket's key
```

The emitted credentials (`access_key_id`, `secret_access_key`, `s3_endpoint`, `bucket_name`) are standard S3-compatible credentials -- point any S3 client at the endpoint. The secret is shown only once (at creation or roll) and is never stored by the service.

Two rules protect workspace backups (buckets whose short name is their workspace's host id, `host-<hex>`):

- `bucket create` reserves the `host-` short-name prefix: creating such a name is refused unless a workspace record with that host id exists for your account, so a generic bucket can never collide with a backup bucket.

- `bucket destroy` (with or without `--force`) refuses to destroy a workspace-backup bucket whose workspace record is still ACTIVE -- destroy the workspace first. Destroyed workspaces' backups are retained for 30 days and then reaped automatically by the connector (see the Imbue Studio backup-retention docs).

**Note:** total storage across all your buckets is capped by your plan's quota. While over the cap, an hourly server-side sweep turns your bucket keys read-only (the same credentials keep working for reads); they are restored automatically once you are back under quota, and an account over its storage quota cannot create new buckets.

A read-only key cannot delete data (restic's `forget`/`prune` need full write access), so getting back under quota goes through a **cleanup grant**:

```bash
# Temporarily restore your downgraded keys to readwrite so cleanup can run.
mngr imbue_cloud account cleanup-grant

# ... run restic forget/prune (or delete objects) against your buckets ...

# Re-measure and settle: restores your keys immediately if you are now under
# quota, or re-downgrades if not.
mngr imbue_cloud account recheck-storage
```

Grants that actually reduce usage are unlimited; only grants that free nothing count against a small rolling budget (so a grant cannot be farmed for extra write time). `recheck-storage` also works standalone -- if you dropped under quota some other way, it restores your keys without waiting for the hourly sweep.

## Sync (transport for the minds app)

`mngr imbue_cloud sync ...` is pure transport for the per-account sync features the minds desktop app builds on: workspace records, the password-wrapped key bundle, per-account documents, and the account's data key. The plugin never encrypts, decrypts, or interprets the payloads; every verb emits JSON on stdout (errors are a JSON body on stderr), and the push verbs read their document from stdin or `--input-file`.

```bash
# Workspace records: pull all, push one (CAS on revision), delete one, or
# retire one (kept as a destroyed tombstone when it holds anything to recover).
# A push sends the fields its document gives: the connector keeps its stored
# value for a field left out, and clears one given as null.
mngr imbue_cloud sync records pull
mngr imbue_cloud sync records push --input-file record.json
mngr imbue_cloud sync records delete agent-<hex>
mngr imbue_cloud sync records retire agent-<hex>

# The password-wrapped key bundle. A push replaces the stored bundle outright,
# or only under one of two conditions: --if-absent stores it only when the
# account has none, and --if-wrapped-dek only while the stored bundle's
# wrapped_dek is still the value given.
mngr imbue_cloud sync bundle pull
mngr imbue_cloud sync bundle push --input-file bundle.json
mngr imbue_cloud sync bundle push --input-file bundle.json --if-absent
mngr imbue_cloud sync bundle push --input-file bundle.json --if-wrapped-dek <base64>
mngr imbue_cloud sync bundle delete

# Strip every client-encrypted blob (records and documents) server-side.
mngr imbue_cloud sync scrub-secrets
```

### The account's data key

An account's client-encrypted blobs (a record's `encrypted_secrets`, a document's `encrypted_payload`) are sealed under its data key: the key its bundle wraps, or its default key while it has no bundle and so no master password. See [`specs/master-password/spec.md`](../../specs/master-password/spec.md).

```bash
# {default_key: <base64 of 32 bytes>}: the key the connector derives for the
# account, answered whether or not it has a bundle.
mngr imbue_cloud sync default-key

# {records: [{workspace_id, revision, provider_kind, encrypted_secrets}],
#  documents: [{kind, doc_id, revision, encrypted_payload}]}: every row of the
# account that holds a sealed blob, destroyed records included.
mngr imbue_cloud sync sealed-blobs

# Change the data key: the connector replaces the bundle and every listed blob
# together, or changes nothing. Emits the rows it replaced at their new
# revisions: {records: [{workspace_id, revision}], documents: [{kind, doc_id, revision}]}.
mngr imbue_cloud sync rekey --input-file rekey.json
```

A rekey request is `{expected_wrapped_dek, bundle, records: [{workspace_id, revision, encrypted_secrets}], documents: [{kind, doc_id, revision, encrypted_payload}]}`, and each of those four members is required. `expected_wrapped_dek` is null when the account is expected to have no bundle, `bundle` is null to leave it with none, and an entry's blob is null when the stored one could not be opened, which leaves it as stored. The two lists are the rows `sync sealed-blobs` answers, each at the revision it was read at. A request may also carry `sealing_key_check`, the check value of the key its blobs are sealed under: it is sent with the request, and the connector refuses one that names a key other than the one the account is left with (the bundle's, or the account's default key when `bundle` is null). A request without the member is sent without it, and no key is compared.

A bundle may carry `key_check`, the check value of the data key it wraps. `sync bundle pull` prints it when the stored bundle carries one and leaves the member out otherwise, and a bundle pushed without it is stored with none. A record or document push may carry `sealing_key_check`, the check value of the key its blob was sealed under: it is sent with the push and is no part of what the connector stores or answers.

The connector's refusals over the data key are JSON errors that carry its `code` beside `error_class`:

- `bundle_changed` (`ImbueCloudKeyBundleChangedError`): the stored bundle is not the one `--if-wrapped-dek` or a rekey's `expected_wrapped_dek` names.
- `bundle_exists` (`ImbueCloudKeyBundleExistsError`): `--if-absent` found a bundle.
- `blobs_changed` (`ImbueCloudSealedBlobsChangedError`): a rekey does not list the account's sealed blobs at their stored revisions.
- `master_password_required` (`ImbueCloudMasterPasswordRequiredError`): the account has no bundle, or would be left with none, and the request concerns a blob only a master password may protect (a document's payload, or the encrypted part of a record that is not on Imbue Cloud).
- `key_not_current` (`ImbueCloudKeyNotCurrentError`): a push's `sealing_key_check` names a key that is not the account's, or a rekey's names a key other than the one it leaves the account with.
- `default_key_unavailable` (`ImbueCloudDefaultKeyUnavailableError`): the connector cannot derive the default key.
- `rotation_not_in_progress` (`ImbueCloudDefaultKeyRotationNotInProgressError`): the operator's default-key rotation sweep was asked of a connector that is not between two secrets. No `sync` verb meets it, only `minds-admin sweep default-key-rotation`.

The `blobs_changed` and `master_password_required` errors also carry `records` (`[{workspace_id}]`) and `documents` (`[{kind, doc_id}]`), naming the rows concerned. Both lists are empty when the refusal names none, as for a record or document push.

### Account documents

Per-account documents (the connector's `/sync/documents/*` routes) hold account-scoped state that follows the user to every device, keyed by a `kind` and a `doc_id`: a plaintext `metadata` object plus an optional client-encrypted `encrypted_payload`. The first kind is `connection` (the cloud connections an account owns).

```bash
# {documents: [...]}, tombstones included so devices can drop local copies.
mngr imbue_cloud sync documents pull --kind connection

# Push one document: revision 1 inserts, otherwise CAS on revision. Only the
# fields present in the input are sent -- leave encrypted_payload out to keep
# the stored payload, send it as null to clear it. A revision conflict is a
# JSON error carrying the server's current row under "stored", and so is the
# refusal of a push to a row of a newer format.
mngr imbue_cloud sync documents push --input-file document.json

# Tombstone one document (idempotent); emits the stored tombstone.
mngr imbue_cloud sync documents delete connection conn-<hex>
```

A document whose `document_format` is newer than this client's `SUPPORTED_DOCUMENT_FORMAT` should be treated as read-only by consumers; the connector refuses pushes below the stored format (`ImbueCloudRecordFormatTooNewError`, whose JSON error carries the stored row under `stored`, for a record push as well) and inserts past the per-kind cap (`ImbueCloudDocumentLimitError`).

## Shared with me (the recipient's side of sharing)

`mngr imbue_cloud shares shared-with-me` lists every active share whose grants name the account: by account id, by verified email, or by the domain of that email (a domain grant surfaces only when it is the owner's own domain and not a public mail provider's). Each entry carries the owner's identity, the workspace's name, each target's share link (for a whole-workspace grant the shell first and then every app the owner's client registered; for a per-app grant that app alone), the account's status (`invited`, `accepted`, or `declined`), and the share's liveness stamp; `matches` is the match set the listing was built from (each share's key, listing version, and this account's response and visit), which a client compares to detect a changed listing (`shares shared-with-me-matches` answers it alone, and `sync records pull` carries it as `shared_with_me_matches`). Discovery only: the workspace's own grants file decides whether a visit is admitted. See [`specs/shared-with-me/spec.md`](../../specs/shared-with-me/spec.md).

```bash
mngr imbue_cloud shares shared-with-me
mngr imbue_cloud shares shared-with-me-matches
mngr imbue_cloud shares respond host-<hex> --response accepted   # or declined, or reported
mngr imbue_cloud shares clear-response host-<hex>                 # a declined share is invited again, or accepted once visited

# The reverse device handoff: a single-use code the desktop's embedded browser
# redeems at GET /accounts/session?code=... for a session on the accounts origin.
mngr imbue_cloud auth browser-session-code
```

A report is a strike against the owner, hides every share of that owner, and cannot be withdrawn (`already_reported`); reports are rate limited per day (`rate_limited`); a response to a share that names no identity of the account fails with `share_not_found`; against a connector that does not serve the listing yet, all four shared-with-me commands fail with `shared_with_me_unavailable`, which a client treats as nothing shared. An owner's `shares push-grants` document may carry `targets` (`{"<app>": {"label", "display_name"}}`) and `workspace_name`, which is where the listing's links and names come from; a document that adds a domain grant on a public mail provider, or on any domain but the owner's own, fails with `grants_refused` and a `refusals` list naming each entry.
