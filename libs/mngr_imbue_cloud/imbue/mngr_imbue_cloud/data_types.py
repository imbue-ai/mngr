from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import Field
from pydantic import SecretStr
from pydantic import computed_field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr_imbue_cloud.errors import InvalidBuildArgError
from imbue.mngr_imbue_cloud.primitives import BareMetalServerDbId
from imbue.mngr_imbue_cloud.primitives import BareMetalServerStatus
from imbue.mngr_imbue_cloud.primitives import DEFAULT_FAST_MODE
from imbue.mngr_imbue_cloud.primitives import FastMode
from imbue.mngr_imbue_cloud.primitives import ImbueCloudAccount
from imbue.mngr_imbue_cloud.primitives import KNOWN_OVH_US_REGIONS
from imbue.mngr_imbue_cloud.primitives import MAX_SUPPORTED_BOX_GENERATION
from imbue.mngr_imbue_cloud.primitives import PoolHostDestroyOutcomeStatus
from imbue.mngr_imbue_cloud.primitives import SliceBakeOutcomeStatus
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId
from imbue.mngr_imbue_cloud.primitives import is_box_exclusive_to_tier
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import SlicePublishedPort
from imbue.mngr_imbue_cloud.wire_types import SyncKeyBundle


class VerificationEmailSendResult(FrozenModel):
    """What became of a request to send an account's verification email."""

    is_sent: bool = Field(description="Whether the email was handed to delivery")
    is_already_verified: bool = Field(description="Whether nothing was sent because the address needs no link")


class BoxManagementTrust(FrozenModel):
    """What a box's slice service user trusts for management SSH, read over SSH."""

    authorized_key_count: int = Field(description="Static public keys in the service user's authorized_keys")
    trusted_ca_public_key: str | None = Field(
        description="The SSH CA public key the box's sshd trusts (None when no CA trust is installed)"
    )


class StorageVolumeState(FrozenModel):
    """What backs the gen-2 storage root right now, as the box reports it."""

    mounted_source: str | None = Field(
        description="The block device mounted at the storage root (None when unmounted)"
    )
    is_encrypted: bool = Field(
        description=(
            "Whether the mounted device is the opened LUKS mapper (an unmounted root is unencrypted: nothing "
            "is protecting the slices on it, whatever the underlying partition holds)"
        )
    )


class SliceProvisionResult(FrozenModel):
    """What a slice provision produced: the VM instance/disk identifiers, the two sshd box ports and the published ports."""

    instance_name: str = Field(description="Slice VM instance name (also the VpsInstanceId)")
    disk_name: str = Field(description="Identifier of the slice's btrfs data disk on the box")
    vm_ssh_host_port: int = Field(description="Box host port forwarded to the VM's root sshd")
    container_ssh_host_port: int = Field(description="Box host port forwarded to the inner container sshd")
    slice_ordinal: int = Field(description="The slice's box-local ordinal (drives its tap/user/subnet names)")
    published_ports: tuple[SlicePublishedPort, ...] = Field(
        default=(),
        description="Every declared guest port with the box port the reserve forwarded to it (specs/published-ports)",
    )


class PoolHostDestroyTarget(FrozenModel):
    """The teardown coordinates of a claimed pool_hosts row: its slice VM and the box hosting it."""

    slice_instance_name: str | None = Field(description="The slice's VM instance name on the box, if recorded")
    box_public_address: str | None = Field(description="SSH-reachable address of the box, if its record exists")
    box_wireguard_address: str | None = Field(
        default=None,
        description=(
            "The box's WireGuard overlay address, if assigned -- the teardown dials it (through a "
            "userspace or interface tunnel) instead of the public address when reachable (a "
            "locked-down box drops direct :22)"
        ),
    )
    box_wireguard_public_key: str | None = Field(
        default=None,
        description="The box's WireGuard public key, if recorded -- the userspace tunnel's peer key",
    )
    slice_service_user: str | None = Field(
        description="The box's non-root service user that owns the slice VMs, if recorded"
    )
    box_host_public_key: str | None = Field(description="The box's sshd host public key, pinned for the teardown SSH")


class PoolHostDestroyOutcome(FrozenModel):
    """The result of destroying one pool host row (one entry in the destroy report)."""

    pool_host_id: str = Field(description="The pool_hosts row id the destroy targeted")
    status: PoolHostDestroyOutcomeStatus = Field(description="How the row/VM ended up")
    detail: str | None = Field(default=None, description="Human-readable elaboration (failure reason, skip cause)")


class PoolHostDestroyReport(FrozenModel):
    """The summary the destroy commands emit: per-host outcomes plus counts.

    ``already_gone`` counts as destroyed (the desired end state -- the row is gone --
    so re-running the same id list after a partial failure converges cleanly).
    """

    requested: int = Field(description="Number of (unique) pool hosts the invocation targeted")
    destroyed: int = Field(description="Hosts destroyed (including rows that were already gone)")
    skipped: int = Field(description="Hosts skipped because their row is leased")
    failed: int = Field(description="Hosts whose teardown failed (their rows stay 'removing' for retry)")
    hosts: tuple[PoolHostDestroyOutcome, ...] = Field(description="Per-host outcomes, in input order")


class SliceBakeOutcome(FrozenModel):
    """The result of baking one slice pool host (one entry in the bake report)."""

    host_name: str = Field(description="The baked host's generated name")
    server_id: str = Field(description="The bare_metal_servers row id the slice was carved on")
    status: SliceBakeOutcomeStatus = Field(description="Whether the bake succeeded")
    host_id: str | None = Field(default=None, description="The baked mngr host id (succeeded only)")
    agent_id: str | None = Field(default=None, description="The baked services agent id (succeeded only)")
    vm_ssh_port: int | None = Field(default=None, description="Box port forwarded to the VM sshd (succeeded only)")
    container_ssh_port: int | None = Field(
        default=None, description="Box port forwarded to the container sshd (succeeded only)"
    )
    attributes: dict[str, Any] | None = Field(
        default=None, description="Lease attributes stamped on the pool row (succeeded only)"
    )
    published_ports: tuple[SlicePublishedPort, ...] = Field(
        default=(),
        description="The box ports forwarded to the template's declared guest ports (succeeded only)",
    )
    error: str | None = Field(default=None, description="The failure description (failed only)")


class SliceBakeReport(FrozenModel):
    """The summary the operator pool bake (``pool create``) emits: per-slice outcomes plus counts."""

    requested: int = Field(description="Number of slices the invocation tried to bake")
    succeeded: int = Field(description="Slices baked and inserted into the pool")
    failed: int = Field(description="Slices that failed to bake (their VMs are rolled back/reaped)")
    slices: tuple[SliceBakeOutcome, ...] = Field(description="Per-slice outcomes, in completion order")


class OrphanReapReport(FrozenModel):
    """What one orphan reap did (or, dry-run, would do) on a box."""

    server_id: str = Field(description="The bare_metal_servers row id of the reaped box")
    is_dry_run: bool = Field(description="Whether the reap only reported, without destroying anything")
    reaped_instances: tuple[str, ...] = Field(description="Rowless, stopped, old slice VMs destroyed (or to destroy)")
    reaped_disks: tuple[str, ...] = Field(
        description="Rowless data disks whose slice VM is gone (not running, not spared) deleted (or to delete)"
    )
    spared_instances: tuple[str, ...] = Field(
        description="Rowless slice VMs left alone because they are running or younger than a bake"
    )
    failed: tuple[str, ...] = Field(description="Resources whose destroy failed (logged; the next reap retries)")


class WarmCacheReport(FrozenModel):
    """The summary the cache pre-warm (``pool warm-cache``) emits."""

    cache_tag: str = Field(description="The content-addressed image-cache tag the warm targeted")
    server_id: str = Field(description="The bare_metal_servers row id of the warmed box")
    was_tar_already_present: bool = Field(description="Whether the box already held the tar (cheap no-op)")
    is_warmed: bool = Field(description="Whether the box holds the tar now")
    slices: tuple[SliceBakeOutcome, ...] = Field(
        description=(
            "The throwaway seed slice's final outcome -- the first success or the last retried "
            "failure (empty on a no-op)"
        )
    )


class BoxTierAudit(FrozenModel):
    """What one bare-metal box actually carries, read over SSH rather than from the DB.

    The machine accounting in the operator ``server list`` counts only the querying env's own
    ``pool_hosts`` rows, so another env's slices -- and in particular another
    *tier's* -- are invisible to it. This is the on-box truth: every env's slices,
    plus the two ways a box drifts across tiers.
    """

    server_id: str = Field(description="The bare_metal_servers row id of the audited box")
    public_address: str = Field(description="SSH-reachable public address the audit reached the box at")
    machine_capacity: int = Field(description="Default-size machines the box's RAM budget holds")
    box_used_machines: int = Field(description="Slice resources actually on the box, across every env (plus legacy)")
    authorized_key_count: int = Field(description="Static public keys authorized for the box's slice service user")
    expected_authorized_key_count: int = Field(description="Static keys the box should authorize (none)")
    trusted_ca_public_key: str | None = Field(
        description="The SSH CA public key the box's sshd trusts, when it trusts one"
    )
    is_trusted_ca_correct: bool = Field(description="Whether the box trusts exactly the owning tier's SSH CA")
    foreign_tier_slices: tuple[str, ...] = Field(
        description="Slice resources on the box stamped for an env belonging to another tier, sorted"
    )
    degraded_md_arrays: tuple[str, ...] = Field(
        description="md RAID arrays on the box running with a failed member (from /proc/mdstat)"
    )
    raw_swap_devices: tuple[str, ...] = Field(
        description=(
            "Swap devices that are raw (non-md) partitions, i.e. unmirrored -- a disk death loses "
            "their pages and SIGBUS-kills processes; fixed by a prep re-run (from /proc/swaps)"
        )
    )
    is_storage_encrypted: bool = Field(
        description=(
            "Whether the storage root is mounted from its opened LUKS mapper, so every slice disk on "
            "the box is ciphertext at rest (a box reading false is either locked -- its TPM unlock failed "
            "at boot -- or was prepped before storage encryption existed and must be drained and repaved)"
        )
    )

    @computed_field
    @property
    def is_exclusive_to_tier(self) -> bool:
        """Whether a bake onto this box would pass the tier-exclusivity guard."""
        return is_box_exclusive_to_tier(
            authorized_key_count=self.authorized_key_count,
            expected_authorized_key_count=self.expected_authorized_key_count,
            foreign_tier_slice_count=len(self.foreign_tier_slices),
            is_trusted_ca_correct=self.is_trusted_ca_correct,
        )


class UnauditedBox(FrozenModel):
    """A box the audit could not read, and why.

    Reported rather than raised: a fleet audit exists to find boxes in a bad
    state, so one unreachable box must not cost the operator every other box's
    verdict. An unaudited box is explicitly NOT a clean one.
    """

    server_id: str = Field(description="The bare_metal_servers row id of the box that could not be read")
    public_address: str | None = Field(description="The box's recorded address (None when the row has none)")
    reason: str = Field(description="Why the audit could not read the box")


class BoxTierAuditReport(FrozenModel):
    """The summary ``server list --verify-occupancy`` emits: per-box audits plus counts."""

    env_name: str | None = Field(description="Env whose tier the boxes were audited against (None when not given)")
    is_foreign_tier_checked: bool = Field(
        description=(
            "Whether the foreign-tier-slice half of the audit ran. False without an env name: "
            "the tier to compare against is then unknown, so an empty foreign_tier_slices means "
            "'not checked', NOT 'clean'."
        )
    )
    exclusive: int = Field(description="Boxes that belong solely to this tier")
    contaminated: int = Field(description="Boxes a bake would now refuse (foreign-tier slice or extra key)")
    unaudited: int = Field(description="Boxes that could not be read, so their state is unknown")
    boxes: tuple[BoxTierAudit, ...] = Field(description="Per-box audits, in fleet-table order")
    unaudited_boxes: tuple[UnauditedBox, ...] = Field(description="Boxes that could not be read, in fleet-table order")


class LeaseAttributes(FrozenModel):
    """Attributes describing what kind of pool host a request needs.

    Sent in the body of POST /hosts/lease as a flexible JSONB-matched dict.
    Only fields explicitly set are included in the request, so the connector
    will not constrain on fields the caller does not care about.
    """

    repo_url: str | None = Field(default=None, description="Repository URL the agent will run from")
    repo_branch_or_tag: str | None = Field(default=None, description="Branch or tag the host was provisioned with")
    cpus: int | None = Field(default=None, description="Number of vCPUs")
    memory_gb: int | None = Field(default=None, description="Memory in GB")
    gpu_count: int | None = Field(default=None, description="Number of GPUs (0 for CPU-only)")

    def to_request_dict(self) -> dict[str, Any]:
        """Drop None values so the connector treats them as 'unconstrained'."""
        return {k: v for k, v in self.model_dump().items() if v is not None}

    def relaxed(self) -> "LeaseAttributes":
        """Drop the version/repo constraints, keeping only resource constraints.

        Used by the slow path: it rebuilds the host from scratch, so the pool
        host's pre-baked ``repo_url`` / ``repo_branch_or_tag`` no longer need to
        match. Keeping ``cpus`` / ``memory_gb`` / ``gpu_count`` ensures the user
        still lands on adequately-sized hardware.
        """
        return LeaseAttributes(
            repo_url=None,
            repo_branch_or_tag=None,
            cpus=self.cpus,
            memory_gb=self.memory_gb,
            gpu_count=self.gpu_count,
        )


class ParsedImbueCloudBuildArgs(FrozenModel):
    """Result of splitting ``mngr create -b`` entries for the imbue_cloud provider.

    The imbue_cloud provider consumes the lease/control keys it recognizes and
    forwards everything else (e.g. ``--file=Dockerfile``, ``.``) verbatim to the
    delegated vps_docker build that the slow path runs.
    """

    attributes: "LeaseAttributes" = Field(description="Lease-attribute filter for the connector")
    account_override: str | None = Field(default=None, description="``-b account=<email>`` override, if any")
    fast_mode: FastMode = Field(description="Whether the fast/adopt path is required or prevented")
    region: str | None = Field(
        default=None,
        description=(
            "``-b region=<dc>`` hard region requirement: only lease a host in this OVH datacenter, "
            "or fail with a clear no-capacity error."
        ),
    )
    passthrough_build_args: tuple[str, ...] = Field(
        default=(),
        description="Unrecognized -b entries forwarded verbatim to the delegated vps_docker build",
    )


_LEASE_ATTRIBUTE_KEYS: frozenset[str] = frozenset(LeaseAttributes.model_fields.keys())
_INTEGER_ATTRIBUTE_KEYS: frozenset[str] = frozenset({"cpus", "memory_gb", "gpu_count"})


def parse_imbue_cloud_build_args(build_args: Sequence[str] | None) -> ParsedImbueCloudBuildArgs:
    """Split mngr's ``-b KEY=VALUE`` entries into lease/control knobs and pass-through args.

    Recognized lease-attribute keys (``repo_url``, ``repo_branch_or_tag``,
    ``cpus``, ``memory_gb``, ``gpu_count``) populate the ``LeaseAttributes``
    filter. ``account`` selects the Imbue Cloud session. ``fast_mode`` selects
    the create path (``require`` / ``prevent``; defaults to
    :data:`DEFAULT_FAST_MODE`). ``region`` is a hard datacenter requirement
    (validated against
    :data:`~imbue.mngr_imbue_cloud.primitives.KNOWN_OVH_US_REGIONS`). Every other
    entry -- including bare positionals like ``.`` and docker flags like
    ``--file=Dockerfile`` -- is preserved verbatim as a pass-through build arg for
    the delegated vps_docker build.

    Raises ``ValueError`` on a malformed recognized key (e.g. a non-integer
    ``cpus``, an unknown ``fast_mode``, or an unknown ``region`` value).
    """
    if not build_args:
        return ParsedImbueCloudBuildArgs(attributes=LeaseAttributes(), fast_mode=DEFAULT_FAST_MODE)
    parsed_attributes: dict[str, Any] = {}
    account_override: str | None = None
    fast_mode = DEFAULT_FAST_MODE
    region: str | None = None
    passthrough: list[str] = []
    for entry in build_args:
        key, separator, value = entry.partition("=")
        key = key.strip()
        value = value.strip()
        if separator and key == "account":
            if not value:
                raise InvalidBuildArgError("build_arg account=<email> requires a non-empty value")
            account_override = value
        elif separator and key == "region":
            # Validate the region against the known OVH-US datacenters so a typo
            # fails fast at create time instead of silently leasing a non-matching
            # (or no) host. An empty value is also rejected here (it's not in the
            # set). ValueError matches the rest of this parser's contract -- the
            # caller (instance.create_host) catches ValueError and wraps it.
            if value not in KNOWN_OVH_US_REGIONS:
                allowed = sorted(KNOWN_OVH_US_REGIONS)
                raise InvalidBuildArgError(f"build_arg region={value!r} must be one of {allowed}")
            region = value
        elif separator and key == "fast_mode":
            try:
                fast_mode = FastMode(value.upper())
            except ValueError as exc:
                allowed = sorted(mode.value.lower() for mode in FastMode)
                raise InvalidBuildArgError(f"build_arg fast_mode={value!r} must be one of {allowed}") from exc
        elif separator and key in _INTEGER_ATTRIBUTE_KEYS:
            try:
                parsed_attributes[key] = int(value)
            except ValueError as exc:
                raise InvalidBuildArgError(f"build_arg {key}={value!r} must be an integer") from exc
        elif separator and key in _LEASE_ATTRIBUTE_KEYS:
            parsed_attributes[key] = value
        else:
            # Unrecognized entry: forward verbatim to the delegated vps_docker
            # build (e.g. ``--file=Dockerfile`` or the ``.`` build context).
            passthrough.append(entry)
    return ParsedImbueCloudBuildArgs(
        attributes=LeaseAttributes(**parsed_attributes),
        account_override=account_override,
        fast_mode=fast_mode,
        region=region,
        passthrough_build_args=tuple(passthrough),
    )


class AuthUser(FrozenModel):
    """User information returned by signin/signup/oauth callbacks."""

    user_id: SuperTokensUserId
    email: ImbueCloudAccount
    display_name: str | None = None


class AuthSession(FrozenModel):
    """Persisted session entry, written to disk per user_id."""

    user_id: SuperTokensUserId
    email: ImbueCloudAccount
    display_name: str | None = None
    profile_picture_url: str | None = Field(
        default=None, description="Public URL of the account's profile picture image, if any"
    )
    access_token: SecretStr = Field(description="SuperTokens JWT access token")
    refresh_token: SecretStr | None = Field(default=None, description="SuperTokens refresh token")
    access_token_expires_at: datetime | None = Field(
        default=None,
        description="UTC datetime at which the access token expires (decoded from JWT exp)",
    )
    is_pending_verification: bool = Field(
        default=False,
        description=(
            "Legacy field, no longer consumed: a session is only saved once the account's "
            "email is verified, so every saved session counts as signed in. Kept so session "
            "files written by older plugin versions still parse; new writes omit it."
        ),
    )


class SessionIdentityRefresh(FrozenModel):
    """What bringing a saved session's name and picture in line with the connector's record came to."""

    session: AuthSession = Field(description="The session as the store holds it once the refresh is done")
    is_changed: bool = Field(description="Whether the name or the picture differed, so the session was saved again")


class SyncRekeyRecordEntry(FrozenModel):
    """One workspace record a rekey lists: the row as the caller read it, and its encrypted part under the new key."""

    workspace_id: str = Field(description="The record's workspace id")
    revision: int = Field(description="The record's revision when the caller read it")
    encrypted_secrets: str | None = Field(
        description=(
            "Base64 of the encrypted part under the new key; None when the caller could not open the stored "
            "one, which the connector then leaves as stored"
        )
    )


class SyncRekeyDocumentEntry(FrozenModel):
    """One account document a rekey lists: the row as the caller read it, and its payload under the new key."""

    kind: str = Field(description="The document's kind")
    doc_id: str = Field(description="The document's id within its kind")
    revision: int = Field(description="The document's revision when the caller read it")
    encrypted_payload: str | None = Field(
        description=(
            "Base64 of the payload under the new key; None when the caller could not open the stored one, "
            "which the connector then leaves as stored"
        )
    )


class SyncRekeyRequest(FrozenModel):
    """The body of ``POST /sync/rekey``: the bundle an account is left with, and every sealed blob under the new key.

    Every member but ``sealing_key_check`` is required, None included, so a
    member left out of a request never reads as "no bundle expected" or
    "leave the account with none".
    """

    expected_wrapped_dek: str | None = Field(
        description="Base64 of the stored bundle's wrapped key as the caller read it; None when it expects no bundle"
    )
    bundle: SyncKeyBundle | None = Field(description="The bundle the account is left with; None to leave it with none")
    records: tuple[SyncRekeyRecordEntry, ...] = Field(
        description="Every record of the account that holds an encrypted part"
    )
    documents: tuple[SyncRekeyDocumentEntry, ...] = Field(
        description="Every document of the account that holds an encrypted payload"
    )
    sealing_key_check: str | None = Field(
        default=None,
        description=(
            "Base64 of the check value of the key the request's blobs are sealed under (opaque here). The "
            "connector refuses a rekey that names a key other than the one it leaves the account with: the "
            "bundle's, or the account's default key when the bundle is None (409 key_not_current)."
        ),
    )


class BareMetalServer(FrozenModel):
    """A rented OVH bare-metal server that we carve into slice VMs.

    Mirrors one ``bare_metal_servers`` row. Resource fields and ``raid_level`` /
    ``slice_service_user`` / ``ovh_service_name`` / ``public_address`` are filled
    in as the box advances through its lifecycle, so they are optional until the
    box reaches the state that populates them.
    """

    id: BareMetalServerDbId = Field(description="Database id (server-side UUID)")
    ovh_order_id: str | None = Field(default=None, description="OVH order id captured at checkout")
    ovh_service_name: str | None = Field(default=None, description="OVH dedicated serviceName (set on delivery)")
    plan_code: str = Field(description="Catalog planCode the box was ordered as")
    region: str = Field(description="OVH datacenter code (e.g. 'vin')")
    public_address: str | None = Field(default=None, description="SSH-reachable public address (set once known)")
    cpu_cores: int | None = Field(default=None, description="Physical CPU cores (detected during install)")
    cpu_threads: int | None = Field(default=None, description="CPU threads (detected during install)")
    ram_gb: int | None = Field(default=None, description="Total RAM in GB (detected during install)")
    disk_gb: int | None = Field(
        default=None,
        description="The box's measured storage partition in GiB (the disk budget's input; recorded at prep)",
    )
    cpu_overcommit_ratio: float | None = Field(
        default=None, description="CPU overcommit factor used to size each machine's vCPUs on this box"
    )
    raid_level: str | None = Field(default=None, description="RAID level set at OS-install time (e.g. 'RAID1')")
    slice_service_user: str | None = Field(
        default=None, description="Non-root OS user that owns the box's slice VMs (set once the box is prepped)"
    )
    box_host_public_key: str | None = Field(
        default=None,
        description=(
            "The box's sshd host public key (port 22), injected by us at OS reinstall so it is "
            "deterministically known. Pinned by admin tooling, the slice clients, and the connector's "
            "slice teardown. None until set at provision."
        ),
    )
    status: BareMetalServerStatus = Field(
        description="Lifecycle state: ordered/delivered/installing/ready/draining/failed"
    )
    created_at: datetime = Field(description="When the row was created")
    updated_at: datetime = Field(description="When the row was last updated")
    box_generation: int = Field(
        default=MAX_SUPPORTED_BOX_GENERATION,
        description=(
            "Which slice-fleet generation this box runs (specs/slice-fleet). Every box in the fleet is "
            "generation 2 (trixie + raw qemu with routed-tap networking); the column is retained."
        ),
    )
    uplink_mbps: int = Field(
        description=(
            "The box's declared uplink rate in Mbit/s (from its plan's bandwidth option, not measured), the "
            "source of truth for per-slice fair-share bandwidth classes, the egress signal, and the "
            "link-speed audit."
        ),
    )
    wireguard_address: str | None = Field(
        default=None,
        description="The box's WireGuard overlay IP for operator management access (assigned at prep).",
    )
    wireguard_public_key: str | None = Field(
        default=None,
        description=(
            "The box's WireGuard public key (the private key is generated on the box at prep and "
            "never leaves it). The rendered operator client configs pin each box peer by it."
        ),
    )


class Gen2BoxDefaultMachineFit(FrozenModel):
    """How a box's estimated disk budget compares with the full complement of default machines its RAM sells."""

    machine_capacity: int = Field(description="Default-size machines the box's RAM budget holds")
    required_disk_budget_gib: int = Field(description="Disk budget (GiB) that full complement needs")
    disk_budget_gib: int = Field(
        description="Disk budget (GiB) estimated from the catalog's usable-disk GB figure, after the storage reserve"
    )

    @property
    def is_sufficient(self) -> bool:
        return self.disk_budget_gib >= self.required_disk_budget_gib

    @property
    def machines_that_fit(self) -> int:
        # Each default machine costs the same slice of the disk budget, so the
        # fit is the budget's whole share of that per-machine cost.
        per_machine_gib = self.required_disk_budget_gib // self.machine_capacity
        return min(self.machine_capacity, self.disk_budget_gib // per_machine_gib)


class BareMetalServerCapacity(FrozenModel):
    """A bare-metal server plus its default-machine accounting, for the admin list view."""

    server: BareMetalServer = Field(description="The bare-metal server")
    machine_capacity: int = Field(description="Default-size machines the box's RAM budget holds")
    used_machines: int = Field(description="Pool rows currently placed on this server")
    free_machines: int = Field(description="Default-size machines still available to bake (capacity - used)")


class PriceLineItem(FrozenModel):
    """One priced component of an OVH order: the plan itself or a selected add-on."""

    plan_code: str = Field(description="OVH planCode of this component (the plan or an add-on)")
    description: str = Field(description="Human-readable label (the catalog invoiceName)")
    monthly: Decimal = Field(description="Recurring month-to-month price in USD (no commitment)")
    one_time_setup: Decimal = Field(description="One-time setup/installation fee in USD (month-to-month term)")


class OrderPricing(FrozenModel):
    """Full month-to-month pricing for an OVH plan plus its selected add-ons.

    The point of this type is that ``recurring_monthly`` already includes every
    selected add-on delta (RAM/storage/bandwidth upgrades), so callers can never
    mistake the catalog's bare base price for the true recurring cost.
    """

    plan_code: str = Field(description="OVH planCode of the ordered plan")
    line_items: tuple[PriceLineItem, ...] = Field(
        description="The plan plus each selected add-on, individually priced"
    )
    recurring_monthly: Decimal = Field(
        description="True monthly cost in USD: base plan plus all selected add-on deltas"
    )
    one_time_setup: Decimal = Field(description="Total one-time setup fee in USD (waived on committed terms)")
    first_payment: Decimal = Field(description="Amount charged at checkout in USD: recurring_monthly + one_time_setup")


class SliceStorageOption(FrozenModel):
    """One orderable storage config for a server, expressed as a disk-budget upgrade over the base."""

    storage_plan_code: str = Field(description="OVH storage add-on planCode (full, plan-suffixed)")
    label: str = Field(description="Short storage label parsed from the planCode (e.g. '2x1920nvme')")
    raid_level: str = Field(
        description="Mirror-based RAID level assumed for usable capacity (RAID1/RAID10/RAID5/MIXED)"
    )
    usable_disk_gb: int = Field(description="Usable disk in GB after RAID, for the whole server")
    extra_disk_budget_gib: int = Field(
        description="Additional estimated disk budget (GiB) for the whole box vs the row's base storage"
    )
    extra_monthly_usd: Decimal = Field(description="Additional month-to-month cost in USD vs the row's base storage")
    dollars_per_extra_gb: Decimal = Field(description="Marginal USD per added usable GB vs base")
    is_units_valid: bool = Field(
        description="Whether this storage config holds the RAM's full complement of default-size machines"
    )


class SlicePricingRow(FrozenModel):
    """Pricing + default-machine capacity for one (server x RAM config), for the operator pricing table.

    Each row is the product of a bare-metal plan and one of its memory configs, priced
    month-to-month with the setup fee amortized over a year, divided across the default-size
    machines the config's RAM budget holds. Storage stays a per-row list of upgrade options
    rather than its own product axis.
    """

    plan_code: str = Field(description="OVH planCode of the bare-metal server")
    server_model: str = Field(description="CPU / server description (e.g. 'Intel Xeon-E 2388G')")
    region: str = Field(description="OVH datacenter code this row is priced for (e.g. 'vin', 'hil')")
    delivery_hours: int = Field(
        description="Fastest advertised delivery time in hours for the base config (from OVH availability; lower = sooner)"
    )
    stock_level: str = Field(
        description="Stock level for that fastest option ('high'/'low'), or '' when OVH reports only a delivery time"
    )
    server_ram_gb: int = Field(description="Total server RAM in GB for this row's memory config")
    cpu_cores: int = Field(description="Physical CPU cores")
    cpu_threads: int = Field(description="CPU threads")
    box_total_units: int = Field(description="Sellable unit budget of the box (RAM minus the host reserve)")
    machine_capacity: int = Field(description="Default-size machines the RAM budget holds")
    vcpus_per_machine: int = Field(description="vCPUs a default-size machine gets after CPU overcommit")
    disk_budget_gib: int = Field(
        description="Estimated disk budget (GiB) of the box with the base (cheapest in-region) storage"
    )
    base_storage_label: str = Field(description="The cheapest in-region storage backing the base price/disk columns")
    recurring_monthly_usd: Decimal = Field(
        description="True month-to-month cost: base plan + RAM + base-storage deltas"
    )
    one_time_setup_usd: Decimal = Field(description="One-time setup fee in USD")
    amortized_monthly_usd: Decimal = Field(description="recurring_monthly + setup/12 (setup amortized over one year)")
    price_per_machine_usd: Decimal = Field(description="amortized_monthly / machine_capacity -- the primary sort key")
    storage_options: tuple[SliceStorageOption, ...] = Field(
        description="Other in-region storage configs as disk-budget upgrades (not splatted into their own rows)"
    )
    is_units_valid: bool = Field(
        default=False,
        description=(
            "Whether the base storage passes the units-valid guard (specs/slice-fleet): its disk "
            "budget holds the RAM's full complement of default-size machines, so the config is orderable."
        ),
    )
