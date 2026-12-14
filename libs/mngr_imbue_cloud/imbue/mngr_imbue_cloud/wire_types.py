"""Wire models for remote_service_connector responses.

Everything in this file describes a connector HTTP response shape and MUST
inherit :class:`~imbue.mngr_imbue_cloud.wire.WireModel` (and enums here
:class:`~imbue.mngr_imbue_cloud.wire.WireEnum`), so already-shipped clients
tolerate additive server changes. Internal models (CLI reports, DB mirrors,
request-side objects) do not belong here -- they stay strict in
``data_types.py``. See ``wire.py`` for the forward-compatibility contract.
"""

from decimal import Decimal
from enum import auto
from typing import Any

from pydantic import AnyUrl
from pydantic import Field
from pydantic import SecretStr

from imbue.mngr_imbue_cloud.primitives import LeaseDbId
from imbue.mngr_imbue_cloud.primitives import R2AccessKeyId
from imbue.mngr_imbue_cloud.primitives import SuperTokensUserId
from imbue.mngr_imbue_cloud.wire import WireEnum
from imbue.mngr_imbue_cloud.wire import WireModel

# The newest workspace-record semantics this client understands. A record
# whose wire ``record_format`` exceeds this is treated as read-only ("update
# the app to manage this machine"): no pushes, no tombstone/destroy, no
# release, no disassociation. Bumped only for semantically breaking record
# changes -- purely additive display fields ride the server's
# preserve-on-absent merge without a bump.
SUPPORTED_RECORD_FORMAT: int = 1

# The newest account-document semantics this client understands; the same
# read-only rule as SUPPORTED_RECORD_FORMAT, applied per document. The
# plugin itself never interprets documents, so this exists for the consumers
# (minds) to compare against a document's wire ``document_format``.
SUPPORTED_DOCUMENT_FORMAT: int = 1


class WorkspaceStatus(WireEnum):
    """Wire lifecycle status of a remote workspace (GET /workspaces).

    ``running`` maps from the connector-internal ``leased``. ``stopping``
    means the VM is halted and its upload is in flight (the connector
    refuses starts until it lands on ``stopped``); ``stopped`` means the
    artifact is in object storage, with the halted local VM kept through the
    retention window for a restart in place before the slot is freed;
    ``starting`` means a supervisor is restoring it; ``crashed`` means an
    operator abandoned it (recover from backup).
    ``unknown`` is never sent by the server: it is the client-side coercion
    of a status value this client version does not recognize (a newer
    server), rendered as "shown but not actionable".
    """

    RUNNING = auto()
    STOPPING = auto()
    STOPPED = auto()
    STARTING = auto()
    CRASHED = auto()
    UNKNOWN = auto()


class WorkspaceStopKind(WireEnum):
    """Why a remote workspace's current stop happened, and so who may start it again (GET /workspaces).

    ``owner`` is the user's own stop from any of their devices; ``idle`` an
    operator stop to free capacity -- both are the owner's to end. ``maintenance``
    is an operator hold (a fleet migration or repair) and ``suspension`` the
    account suspend fan-out: the connector refuses owner starts of both, and the
    machine comes back through an operator start (or, for a suspension, becomes
    ``idle`` at unsuspend). ``retired`` is a workspace that can never run again
    (its version cannot run on the gen-2 fleet; its data was archived for its
    owner): the connector refuses every start of it, the operator's included.
    ``unknown`` is never sent: it is the client-side coercion of a kind this
    client version does not recognize, treated as not the owner's to start.
    """

    OWNER = auto()
    MAINTENANCE = auto()
    IDLE = auto()
    SUSPENSION = auto()
    RETIRED = auto()
    UNKNOWN = auto()


class R2BucketAccess(WireEnum):
    """Access scope of an R2 bucket key: 'read' or 'readwrite' (lowercase wire form).

    ``unknown`` is the client-side coercion of a scope this client version
    does not recognize; consumers treat it exactly like ``read`` (the
    conservative interpretation).
    """

    READ = auto()
    READWRITE = auto()
    UNKNOWN = auto()


class AuthRawResponse(WireModel):
    """Subset of ``/auth/*`` response that we care about.

    The connector's response shape is:
    ``{status, message, user, tokens, needs_email_verification}``.
    """

    status: str
    message: str | None = None
    user: dict[str, Any] | None = None
    tokens: dict[str, Any] | None = None
    needs_email_verification: bool = False


class PaidListEntry(WireModel):
    """One row of a connector paid-list table (a domain or an email).

    ``value`` holds the domain (e.g. ``imbue.com``) or full email; the
    connector normalizes it to lowercase on write. Rows are never hard
    deleted -- ``is_paid`` flips to False on removal and ``updated_at``
    records when that happened.
    """

    value: str = Field(description="The allowed domain or email (lowercased)")
    is_paid: bool = Field(description="Whether this entry currently grants paid access")
    created_at: str = Field(description="When the row was first inserted")
    updated_at: str = Field(description="When is_paid was last changed")


class PublishedPortProtocol(WireEnum):
    """The transport protocol of a published port as the connector spells it (``tcp`` / ``udp``).

    ``unknown`` is never sent: it is the client-side coercion of a protocol
    this client version does not recognize, and such an entry is reported as
    no endpoint rather than guessed at.
    """

    TCP = auto()
    UDP = auto()
    UNKNOWN = auto()


class PublishedPortInfo(WireModel):
    """One published port of a leased slice (specs/published-ports): the declared guest port and the box port forwarding to it."""

    guest_port: int = Field(description="The declared port inside the container")
    protocol: PublishedPortProtocol = Field(description="The declared transport protocol")
    host_port: int = Field(description="The box port DNAT'd to the guest port; re-picked on every restore")


class LeaseResult(WireModel):
    """Server response from POST /hosts/lease."""

    host_db_id: LeaseDbId = Field(description="Database id of the leased host (UUID)")
    vps_address: str = Field(
        description=(
            "SSH-reachable address of the leased host's bare-metal box (the box's public "
            "address that the slice VM is reached through)."
        )
    )
    ssh_port: int = Field(description="SSH port for the VPS itself (root)")
    ssh_user: str = Field(description="SSH username on the VPS")
    container_ssh_port: int = Field(description="Port that maps to the docker container's sshd")
    agent_id: str = Field(description="Pre-baked mngr agent id on the host")
    host_id: str = Field(description="Pre-baked mngr host id")
    host_name: str = Field(description="User-chosen friendly name for the leased host")
    attributes: dict[str, Any] = Field(default_factory=dict, description="Attributes the row was matched against")
    outer_host_public_key: str | None = Field(
        default=None,
        description=(
            "The VPS/VM-root sshd host public key (port ssh_port). Pinned for strict host-key "
            "checking on the outer connection; None only against a connector too old to return it."
        ),
    )
    container_host_public_key: str | None = Field(
        default=None,
        description=(
            "The docker container sshd host public key (port container_ssh_port). Pinned for the "
            "agent connection on the fast/adopt path; None only against a connector too old to return it."
        ),
    )
    box_generation: int = Field(
        default=1,
        description=(
            "Slice-fleet generation of the leased host's box (specs/slice-fleet). The fleet is "
            "generation 2; the field is retained for the retired generation-1 rows the connector "
            "still lists, and defaults to 1 against a connector too old to return it."
        ),
    )
    memory_units: int | None = Field(
        default=None,
        description=(
            "The machine's current size in units (1 unit = 1GiB guest RAM; specs/slice-fleet). None "
            "against a connector too old to return it."
        ),
    )
    disk_gb: int | None = Field(
        default=None,
        description=(
            "The machine's data-disk size in GB (grow-only; specs/slice-fleet). None against a connector "
            "too old to return it."
        ),
    )
    published_ports: tuple[PublishedPortInfo, ...] = Field(
        default=(),
        description=(
            "The slice's published ports (specs/published-ports), reachable at vps_address; empty for a "
            "host baked without them or against a connector too old to return them."
        ),
    )


class WorkspaceInfo(WireModel):
    """One entry from GET /workspaces: a workspace in any lifecycle state.

    Placement fields (``vps_address`` and the two ports) stay set on a
    just-stopped workspace through the retention window (its halted local VM
    is kept for a restart in place) and are None once the retention finalize
    frees the slot -- the VM then exists only as encrypted objects in the
    tier's storage bucket. ``status`` uses the wire lifecycle vocabulary
    (:class:`WorkspaceStatus`).
    """

    host_db_id: LeaseDbId = Field(description="Durable workspace identity (the connector row id)")
    status: WorkspaceStatus = Field(
        description=(
            "Lifecycle status: running/stopping/stopped/starting/crashed on the wire; an "
            "unrecognized value (a newer server) coerces to UNKNOWN client-side"
        )
    )
    vps_address: str | None = Field(
        default=None, description="Box address (None once fully stopped; see class docstring)"
    )
    ssh_port: int | None = Field(
        default=None, description="VM-root forwarded port (None once fully stopped; see class docstring)"
    )
    ssh_user: str = Field(default="root", description="SSH user on the VM")
    container_ssh_port: int | None = Field(
        default=None, description="Container forwarded port (None once fully stopped; see class docstring)"
    )
    agent_id: str = Field(description="Pre-baked mngr agent id")
    host_id: str = Field(description="mngr host id")
    host_name: str = Field(description="User-chosen friendly name")
    attributes: dict[str, Any] = Field(default_factory=dict, description="Lease attributes")
    leased_at: str = Field(default="", description="ISO-8601 lease timestamp")
    stop_requested_at: str | None = Field(default=None, description="When the current/last stop was requested")
    stopped_at: str | None = Field(default=None, description="When the workspace reached stopped")
    transition_error: str | None = Field(default=None, description="Last stop/start failure, if any")
    outer_host_public_key: str | None = Field(default=None, description="Pinned VM-root sshd host key")
    container_host_public_key: str | None = Field(default=None, description="Pinned container sshd host key")
    box_generation: int = Field(
        default=1,
        description=(
            "Slice-fleet generation of the workspace's placement (specs/slice-fleet). The fleet is "
            "generation 2; retired generation-1 rows keep their value. Defaults to 1 against a "
            "connector too old to return it."
        ),
    )
    memory_units: int | None = Field(
        default=None,
        description=(
            "The machine's current size in units (1 unit = 1GiB guest RAM; specs/slice-fleet). None "
            "against a connector too old to return it."
        ),
    )
    target_memory_units: int | None = Field(
        default=None,
        description=(
            "A pending resize's unit target, applied at the machine's next start; None when no "
            "resize is pending (or against an older connector)."
        ),
    )
    stop_kind: WorkspaceStopKind | None = Field(
        default=None,
        description=(
            "Why the current stop happened (:class:`WorkspaceStopKind`); None while running, for a stop "
            "recorded before the connector had kinds (read as owner), or against a connector too old to "
            "return it"
        ),
    )
    disk_gb: int | None = Field(
        default=None,
        description="The machine's data-disk size in GB (grow-only). None against a connector too old to return it.",
    )
    target_disk_gb: int | None = Field(
        default=None,
        description=(
            "A pending disk grow's GB target, applied at the machine's next start; None when no "
            "grow is pending (or against an older connector)."
        ),
    )
    published_ports: tuple[PublishedPortInfo, ...] = Field(
        default=(),
        description=(
            "The slice's published ports at its current placement (specs/published-ports); empty once "
            "fully stopped (like the sshd ports), for a host baked without them, or against an older connector."
        ),
    )


class LeasedHostInfo(WireModel):
    """One entry from GET /hosts."""

    host_db_id: LeaseDbId
    vps_address: str = Field(
        description="SSH-reachable address of the leased host's bare-metal box (reaches the slice VM)."
    )
    ssh_port: int
    ssh_user: str
    container_ssh_port: int
    agent_id: str
    host_id: str
    host_name: str = Field(description="User-chosen friendly name for the leased host")
    attributes: dict[str, Any] = Field(default_factory=dict)
    leased_at: str = Field(description="ISO-8601 timestamp")
    outer_host_public_key: str | None = Field(
        default=None, description="The VPS/VM-root sshd host public key, if known"
    )
    container_host_public_key: str | None = Field(
        default=None, description="The docker container sshd host public key, if known"
    )
    published_ports: tuple[PublishedPortInfo, ...] = Field(
        default=(),
        description="The slice's published ports (specs/published-ports); empty for a host baked without them",
    )


class LiteLLMKeyMaterial(WireModel):
    """Key + base URL returned by POST /keys/create."""

    key: SecretStr
    base_url: AnyUrl


class LiteLLMKeyInfo(WireModel):
    """Metadata about a LiteLLM virtual key."""

    token: str
    key_alias: str | None = None
    key_name: str | None = None
    spend: Decimal = Decimal("0")
    max_budget: Decimal | None = None
    budget_duration: str | None = None
    user_id: str | None = None


class ShareRelayEndpoint(WireModel):
    """One relay a shared workspace tunnels to: its registered id and tunnel-control endpoint."""

    relay_id: str = Field(description="The relay's registered id (relay-<hex>)")
    endpoint: str = Field(description="host:port the workspace's frpc dials")


class ShareRelayLogin(WireModel):
    """One relay's last tunnel Login stamp for a share (from the status document)."""

    relay_id: str = Field(description="The relay's registered id (relay-<hex>)")
    last_login_at: str | None = Field(default=None, description="When the share's tunnel last logged into this relay")


class ShareInfo(WireModel):
    """One workspace's self-hosted share record (the relay-based sharing model)."""

    host_id: str = Field(description="The workspace's host coordinate (host-<32hex>)")
    workspace_id: str | None = Field(
        default=None,
        description=(
            "The workspace the share is keyed by (agent-<32hex>); None on rows old clients created or "
            "against a connector that predates workspace-keyed shares"
        ),
    )
    workspace_domain: str = Field(description="The share's registrable base, host-<hex>.<user>.<region>.<domain>")
    region: str = Field(description="Relay region code the share is served from")
    state: str = Field(description="'active' while shared; 'inactive' after unshare")
    relay_endpoints: tuple[ShareRelayEndpoint, ...] = Field(
        default=(), description="Every relay of the share's region the workspace tunnels to"
    )
    relays: tuple[ShareRelayLogin, ...] = Field(
        default=(), description="Per-relay tunnel login stamps (status documents only; empty elsewhere)"
    )
    relay_token: SecretStr | None = Field(
        default=None, description="Opaque per-share relay token; returned once at share-enable"
    )
    last_tunnel_login_at: str | None = Field(default=None, description="Last relay tunnel Login stamp (any relay)")
    last_seen_at: str | None = Field(
        default=None,
        description=(
            "When the workspace's tunnel last proved itself alive (a relay Login or heartbeat, stamped at most "
            "once per fifteen minutes); None for a share not seen since the connector started recording it, or "
            "against a connector that predates the field"
        ),
    )
    created_at: str | None = Field(default=None, description="When the share row was created (connector timestamp)")
    updated_at: str | None = Field(default=None, description="When the share row last changed (connector timestamp)")
    entry_label: str | None = Field(
        default=None,
        description="The workspace's shell-service origin label the hosted chrome enters at; None until recorded",
    )
    share_label: str | None = Field(
        default=None, description="The minted leading label of a workspace-keyed share's domain; None on a legacy row"
    )
    cert_not_after: str | None = Field(default=None, description="Expiry of the newest issued certificate")
    chrome_origin: str | None = Field(
        default=None,
        description=(
            "The tier's hosted web-chrome origin (e.g. https://studio.imbue.com), for clients to stamp "
            "into the workspace's share.env as SHARE_CHROME_ORIGIN. None from a connector that predates "
            "the field or a tier with no chrome origin configured; clients then fall back to the "
            "connector origin (today's behavior)."
        ),
    )
    needs_reshare: bool = Field(
        default=False,
        description=(
            "True while the share is active on a content domain the tier no longer serves: the "
            "next re-share moves it to a fresh domain on the current apex. False from a connector "
            "that predates the field."
        ),
    )
    media_port: int | None = Field(
        default=None,
        description=(
            "The relay TCP port allocated to the share for the Screen's media proxy "
            "(specs/screen-studio-integration/spec.md, section 6); None from a connector that predates "
            "the field, a share not yet re-shared since it exists, or a region whose range is exhausted."
        ),
    )


class InvitationOutcome(WireEnum):
    """What a granter may learn about an invitation (specs/inviting-granted-visitors/spec.md, O1)."""

    INVITED = auto()
    COULD_NOT_INVITE = auto()
    OVER_ALLOWANCE = auto()
    TOO_SOON = auto()
    JOINED = auto()
    UNKNOWN = auto()


class InvitationResult(WireModel):
    """What ``POST /shares/{host_id}/invitations`` answers."""

    outcome: InvitationOutcome = Field(description="The granter-visible outcome of the attempt")
    invited_at: str | None = Field(default=None, description="When the delivery was sent, for an invited outcome")


class InvitationOutcomeEntry(WireModel):
    """One open user or email grant of a share and what the granter may learn about it."""

    kind: str = Field(description="'user' or 'email'")
    value: str = Field(description="The account id or the address")
    app: str = Field(description="The app the grant is on (system_interface for the whole workspace)")
    outcome: InvitationOutcome | None = Field(default=None, description="The outcome; None when nothing to say")
    invited_at: str | None = Field(default=None, description="When the last delivery that left Imbue was sent")
    joined_at: str | None = Field(default=None, description="The grantee's first authorized visit")
    last_visited_at: str | None = Field(default=None, description="The grantee's latest authorized visit")


class MobileAccessLinkOutcome(WireEnum):
    """How a request to be emailed a workspace's link ended."""

    SENT = auto()
    FAILED = auto()
    UNKNOWN = auto()


class MobileAccessLinkResult(WireModel):
    """What ``POST /shares/{host_id}/mobile-access-link`` answers."""

    outcome: MobileAccessLinkOutcome = Field(description="How the request ended")
    recipient_email: str = Field(default="", description="The requester's own address the message went to")
    sent_at: str | None = Field(default=None, description="When the message went out, for a sent outcome")


class NotificationPreferencesInfo(WireModel):
    """An account's notification preferences (``/accounts/me/notification-preferences``)."""

    email_enabled: bool = Field(default=True, description="Whether notification email may be sent to the account")
    in_app_enabled: bool = Field(default=True, description="Whether in-app notifications may be delivered")


class ShareRelayMap(WireModel):
    """The relay fleet as reported by the connector: region -> tunnel-control endpoints."""

    relay_endpoints_by_region: dict[str, tuple[str, ...]] = Field(
        description="Relay tunnel-control endpoints (host:port) per region code"
    )


class RelayAdminInfo(WireModel):
    """One relay row from the connector's fleet inventory (admin API)."""

    relay_id: str = Field(description="The relay's registered id (relay-<hex>)")
    region: str = Field(description="Region code the relay serves")
    tunnel_endpoint: str = Field(description="host:port the workspaces' frpc dials")
    ip_address: str = Field(description="Public IPv4 (DNS answer + healthz probe target)")
    instance_name: str = Field(description="Human-readable OVH instance name")
    is_active: bool = Field(description="False once retired")
    health: str = Field(description="'healthy' / 'unhealthy' per the connector's sweep")
    consecutive_probe_failures: int = Field(description="Failed healthz probes since the last success")
    tls_cert_sha256: str | None = Field(
        default=None,
        description="Fingerprint of the certificate workspaces pin for the relay; None until its deploy publishes one",
    )


class R2BucketInfo(WireModel):
    """Metadata about an R2 bucket owned by the account."""

    bucket_name: str = Field(description="Full R2 bucket name (<user_id_prefix>--<slug>)")
    s3_endpoint: AnyUrl = Field(description="S3-compatible endpoint for this account")


class R2KeyMaterial(WireModel):
    """A bucket-scoped S3 credential, returned once at key creation."""

    access_key_id: R2AccessKeyId = Field(description="S3 Access Key ID (= the Cloudflare token id)")
    secret_access_key: SecretStr = Field(description="S3 Secret Access Key (shown once, never persisted by us)")
    s3_endpoint: AnyUrl = Field(description="S3-compatible endpoint for this account")
    bucket_name: str = Field(description="Full R2 bucket name this key is scoped to")
    access: R2BucketAccess = Field(description="Access scope: 'read' or 'readwrite'")


class R2KeyInfo(WireModel):
    """Metadata about a bucket key (never includes the secret)."""

    access_key_id: R2AccessKeyId = Field(description="S3 Access Key ID (= the Cloudflare token id)")
    bucket_name: str = Field(description="Full R2 bucket name this key is scoped to")
    access: R2BucketAccess = Field(description="Access scope: 'read' or 'readwrite'")
    alias: str | None = Field(default=None, description="Human-readable alias")
    created_at: str = Field(description="ISO 8601 timestamp when the key was created")
    enforced_access: str | None = Field(
        default=None,
        description=(
            "Storage-quota enforcement state from the connector: 'read' when the sweep downgraded this "
            "key because the account is over its storage quota; 'pending' while a downgrade/restore is "
            "in flight (the live token policy is unconfirmed and treated as read-only); None when the "
            "live token policy matches the intended access."
        ),
    )


class R2BucketCreateResult(WireModel):
    """Result of creating a bucket: the bucket plus its minted default key."""

    bucket: R2BucketInfo = Field(description="The created bucket")
    key: R2KeyMaterial = Field(description="The default key minted alongside the bucket")


class StorageCleanupGrant(WireModel):
    """Result of requesting a storage-cleanup grant (POST /account/storage-cleanup-grant)."""

    status: str = Field(description="'granted' when a grant is active (new or pre-existing), 'not_needed' otherwise")
    expires_at: str | None = Field(default=None, description="When the active grant expires")
    baseline_bytes: int | None = Field(default=None, description="Live usage recorded at grant time")
    keys: tuple[R2KeyInfo, ...] = Field(default=(), description="The account's bucket keys after the grant")


class StorageRecheckResult(WireModel):
    """Result of an on-demand storage recheck (POST /account/storage-recheck)."""

    usage_bytes: int = Field(description="Live total bucket bytes (real-time)")
    limit_bytes: int = Field(description="The account's max_total_bucket_bytes entitlement")
    is_over_quota: bool = Field(description="Whether live usage exceeds the limit")
    is_grant_settled: bool = Field(description="Whether this recheck settled an outstanding cleanup grant")
    keys: tuple[R2KeyInfo, ...] = Field(default=(), description="The account's bucket keys after enforcement")


class BackupStorageMode(WireEnum):
    """Enforcement mode of the account's backup storage (lowercase wire form).

    ``unknown`` is the client-side coercion of a mode this client version
    does not recognize; consumers treat it like ``readonly`` (the
    conservative interpretation).
    """

    ACTIVE = auto()
    READONLY = auto()
    DISABLED = auto()
    UNKNOWN = auto()


class BackupRepositoryCredentials(WireModel):
    """A workspace's backup-repository credentials (POST /backups/repositories and roll-token); the token is shown once."""

    workspace_id: str = Field(description="The workspace the repository belongs to")
    repository_url: str = Field(description="restic repository URL (rest:https://<host>/<user>/<workspace>/)")
    rest_username: str = Field(description="HTTP basic-auth username for the REST backend (the workspace id)")
    rest_password: SecretStr = Field(
        description="HTTP basic-auth password (the repository token; never persisted by us)"
    )


class BackupRepositoryInfo(WireModel):
    """One of the account's backup repositories (GET /backups/repositories)."""

    workspace_id: str = Field(description="The workspace the repository belongs to")
    repository_url: str = Field(description="restic repository URL (rest:https://<host>/<user>/<workspace>/)")
    used_bytes: int = Field(description="Bytes the repository holds, as counted by the backup store")
    created_at: str = Field(description="ISO 8601 timestamp when the repository was created")


class BackupStorageUsage(WireModel):
    """The account's backup storage usage and limits (GET /backups/usage)."""

    used_bytes: int = Field(description="Bytes across every repository of the account")
    quota_bytes: int = Field(description="The soft limit (the max_total_bucket_bytes entitlement)")
    hard_limit_bytes: int = Field(description="The hard limit past which the store refuses data uploads")
    mode: BackupStorageMode = Field(description="Enforcement mode: active, readonly, or disabled")


class AccountEntitlementValues(WireModel):
    """The quota values an account currently holds (mirrors the connector's PlanEntitlements)."""

    max_remote_workspaces: int = Field(description="Max running remote workspaces (leased/stopping/starting)")
    max_total_workspaces: int = Field(description="Max total remote workspaces, running + stopped")
    max_buckets: int = Field(description="Max R2 buckets")
    max_total_bucket_bytes: int = Field(description="Max total bytes across all the account's buckets")
    monthly_llm_spend_usd: float = Field(description="Monthly LLM spend cap in USD (rolling)")
    max_active_synced_workspaces: int = Field(description="Max ACTIVE synced workspace records")
    max_active_machine_units: int | None = Field(
        default=None,
        description=(
            "Max machine units (1 unit = 1GiB guest RAM) summed across running remote machines "
            "(specs/slice-fleet); None against a connector too old to have machine sizing."
        ),
    )
    max_total_machine_disk_gb: int | None = Field(
        default=None,
        description=(
            "Max machine data-disk GB summed across running + stopped remote machines; None against "
            "an older connector."
        ),
    )
    max_shared_workspaces: int | None = Field(
        default=None,
        description="Max workspaces the account may have shared at once; None against an older connector.",
    )


class AccountUsageInfo(WireModel):
    """Live usage numbers for an account (mirrors the connector's AccountUsage)."""

    remote_workspaces: int = Field(description="Current running pool-host leases")
    total_workspaces: int = Field(description="Current total remote workspaces, running + stopped")
    buckets: int = Field(description="Current R2 buckets")
    total_bucket_bytes: int = Field(description="Total bytes across the account's buckets")
    llm_spend_usd_this_period: float = Field(description="LiteLLM aggregate spend in the current budget period")
    llm_budget_resets_at: str | None = Field(default=None, description="When the rolling LLM budget period resets")
    active_synced_workspaces: int = Field(description="Current ACTIVE synced workspace records")
    active_machine_units: int | None = Field(
        default=None,
        description=(
            "Machine units currently counted against max_active_machine_units (running machines, "
            "pending resize targets included); None against an older connector."
        ),
    )
    total_machine_disk_gb: int | None = Field(
        default=None,
        description=(
            "Data-disk GB currently counted against max_total_machine_disk_gb (running + stopped "
            "machines); None against an older connector."
        ),
    )
    shared_workspaces: int | None = Field(
        default=None,
        description=(
            "Active shares currently counted against max_shared_workspaces (a share of a destroyed or "
            "missing workspace counts until it is retired); None against an older connector."
        ),
    )


class AccountInfo(WireModel):
    """An account's plan, entitlement values, and live usage, from GET /account."""

    user_id: SuperTokensUserId = Field(description="SuperTokens user id")
    email: str = Field(description="The account's verified email")
    plan_name: str = Field(description="Current plan name (e.g. 'explorer' or 'ally')")
    entitlements: AccountEntitlementValues = Field(description="The account's current entitlement values")
    usage: AccountUsageInfo = Field(description="Live usage, computed by the connector at request time")
    available_plans: tuple[str, ...] = Field(
        default=(), description="Every plan name currently seeded (for plan-selector UIs)"
    )
    display_name: str | None = Field(
        default=None,
        description="The account's user-editable display name; None when unset or against an older connector",
    )
    profile_picture_url: str | None = Field(
        default=None,
        description="Public URL of the account's profile picture image; None when unset or against an older connector",
    )


class UserIdentity(WireModel):
    """One user's identity record as the connector serves it (GET /users/{id}, GET /users/resolve, contacts).

    ``email`` is present only when the connector reports it verified; the
    connector is the only place that check runs, so no client ever sees an
    unverified address.
    """

    user_id: SuperTokensUserId = Field(description="SuperTokens user id")
    email: str | None = Field(default=None, description="The user's verified email, or None when unverified")
    display_name: str | None = Field(default=None, description="User-editable display name")
    profile_picture_url: str | None = Field(default=None, description="Public URL of the profile picture image")


class PublicProfile(WireModel):
    """One user's public profile (GET /users/{id}/profile): the record's name and profile picture, never its email.

    Served without authentication and without an existence check, so an id
    the connector has never seen answers nulls rather than a 404.
    """

    user_id: SuperTokensUserId = Field(description="SuperTokens user id (echoed from the request path)")
    display_name: str | None = Field(default=None, description="User-editable display name")
    profile_picture_url: str | None = Field(default=None, description="Public URL of the profile picture image")


class ContactEntry(UserIdentity):
    """One row of the caller's contacts list (GET /contacts): the contact's identity plus the owner's annotations."""

    trust_level: str = Field(default="known", description="The owner's private trust level for this contact")
    created_at: str = Field(default="", description="When the contact was added (server timestamp)")


class ShareGrantsPushResult(WireModel):
    """What ``PUT /shares/{host_id}/grants`` answers: the appended count, and everything the share panel reads after a push.

    The share, the outcomes, and the identities are None against a connector
    that predates them, which is "not said", never "none".
    """

    host_id: str = Field(description="The share's host id")
    appended: int = Field(default=0, description="Events appended to the centralized grants table by this push")
    share: ShareInfo | None = Field(
        default=None, description="The share's status document (as GET /shares/{host_id}/status answers it)"
    )
    outcomes: tuple[InvitationOutcomeEntry, ...] | None = Field(
        default=None,
        description="The granter-visible outcome of every open user or email grant (as the outcomes route answers)",
    )
    identities: tuple[UserIdentity, ...] | None = Field(
        default=None, description="The identity record of every granted account the connector knows"
    )


class AdminAccountInfo(AccountInfo):
    """The operator view of an account, from GET /admin/accounts/{email}.

    Extends the user-facing shape with the suspension state and the deletion
    marks, which are operator-facing only (the connector never sends them on
    ``GET /account``).
    """

    suspended_at: str | None = Field(default=None, description="When the account was suspended (None = not suspended)")
    suspended_reason: str | None = Field(
        default=None, description="Operator-recorded suspension reason (internal; never shown to the user)"
    )
    deleted_at: str | None = Field(
        default=None, description="When the account was marked deleted (None = not deleted, or an older connector)"
    )
    deleted_by: str | None = Field(
        default=None, description="Who asked for the deletion, 'holder' or 'operator' (None = not deleted)"
    )
    finalized_at: str | None = Field(
        default=None,
        description="When the deleted account was finalized (None = not deleted, or still in its grace period)",
    )


class SignupCodeInfo(WireModel):
    """One signup code as the connector lists it (GET /admin/signup-codes): never the code or its hash."""

    id: str = Field(description="The row id, the handle `revoke` takes")
    email: str = Field(description="The address the code was issued to (lowercased)")
    plan_name: str | None = Field(default=None, description="Plan pinned for redemption; None means the form's choice")
    note: str | None = Field(default=None, description="Operator note")
    created_at: str = Field(description="When the code was minted")
    expires_at: str | None = Field(default=None, description="When it stops redeeming; None never expires")
    revoked_at: str | None = Field(default=None, description="When it was revoked")
    consumed_at: str | None = Field(default=None, description="When it was redeemed")
    consumed_by_user_id: str | None = Field(default=None, description="The account it was redeemed for")
    is_active: bool = Field(default=False, description="Unconsumed, unrevoked, and unexpired")


class ReferralSummaryInfo(WireModel):
    """One account's referrals: granted, used, outstanding, and how many of the people it brought in were flagged."""

    granted_referrals: int = Field(description="Uses granted on its own link, less any taken back")
    used_referrals: int = Field(description="People who signed up through it")
    remaining_referrals: int = Field(description="Uses still open on it")
    flagged_referees: int = Field(description="People who signed up through it and were later flagged as abusive")


class ReferralLinkInfo(WireModel):
    """One referral link as the connector lists it (specs/studio-referrals/spec.md)."""

    id: str = Field(description="The row id, the handle `revoke` takes")
    url: str = Field(description="The link people open: <accounts origin>/join/<token>")
    owner_user_id: str | None = Field(default=None, description="The account the link belongs to; None for a campaign")
    owner_email: str | None = Field(default=None, description="That account's email")
    is_default: bool = Field(default=False, description="Whether it is the owner's own link, the one Studio shows")
    label: str | None = Field(default=None, description="Staff note")
    max_uses: int = Field(description="How many signups it admits in total")
    used_count: int = Field(description="How many it has admitted")
    remaining_uses: int = Field(description="How many more it admits")
    created_at: str = Field(description="When it was created")
    granted_at: str = Field(description="When uses were last added")
    seen_at: str | None = Field(default=None, description="When the owner last opened their referrals")
    revoked_at: str | None = Field(default=None, description="When staff revoked it")
    is_paused: bool = Field(default=False, description="Whether staff paused this one link")


class ReferralGrant(ReferralLinkInfo):
    """The account's own link after a grant (POST /admin/referrals/grants)."""

    resolved_request: bool = Field(default=False, description="Whether the grant answered an open request")
    referral_summary: ReferralSummaryInfo | None = Field(
        default=None, description="The account's referrals after the grant"
    )


class ReferralCandidateInfo(WireModel):
    """One account staff could grant referrals to, with its referral facts."""

    user_id: str = Field(description="The account")
    email: str | None = Field(default=None, description="Its email")
    plan_name: str = Field(description="Its plan")
    account_created_at: str = Field(description="About when it signed up")
    signup_method: str | None = Field(default=None, description="How it signed up")
    open_request_at: str | None = Field(default=None, description="When it asked for referrals, if a request is open")
    requested_referrals: int | None = Field(default=None, description="How many referrals its open request asks for")
    request_note: str | None = Field(default=None, description="The note on its open request")
    remaining_referrals: int = Field(description="Uses left on its own link")
    granted_referrals: int = Field(description="Uses granted on its own link, less any taken back")
    referred_signups: int = Field(description="Accounts that signed up through its own link")
    flagged_referees: int = Field(default=0, description="Its referees staff flagged")
    referral_summary: ReferralSummaryInfo | None = Field(
        default=None, description="Its referrals so far, flagged referees included"
    )
    was_referred: bool = Field(default=False, description="Whether it joined through a referral link")
    is_flagged: bool = Field(default=False, description="Whether staff flagged it")
    is_paused: bool = Field(default=False, description="Whether staff paused its referrals")


class ReferralCandidatePage(WireModel):
    """One page of GET /admin/referrals/candidates."""

    items: list[ReferralCandidateInfo] = Field(description="This page's accounts, oldest account first")
    total: int = Field(description="Accounts that could be granted referrals, across every page")
    offset: int = Field(default=0, description="Where this page starts")


class ReferralRequestInfo(WireModel):
    """One request for referrals."""

    id: str = Field(description="The row id, the handle `decline` takes")
    user_id: str = Field(description="The account asking")
    email: str | None = Field(default=None, description="Its email")
    created_at: str = Field(description="When it asked")
    resolved_at: str | None = Field(default=None, description="When staff granted or declined it")
    resolution: str | None = Field(default=None, description="granted, ignored or declined; None while new")
    note: str | None = Field(default=None, description="What the account wrote for staff, if anything")
    requested_referrals: int | None = Field(default=None, description="How many referrals the account asked for")
    referral_summary: ReferralSummaryInfo | None = Field(default=None, description="The account's referrals so far")


class ReferralSignupInfo(WireModel):
    """One account that signed up through a referral link: an edge of the referral graph."""

    id: str = Field(description="The row id")
    referral_link_id: str = Field(description="The link it signed up through")
    user_id: str = Field(description="The account that signed up")
    email: str | None = Field(default=None, description="Its email")
    referrer_user_id: str | None = Field(default=None, description="The link's owner; None for a campaign link")
    referrer_email: str | None = Field(default=None, description="The owner's email")
    link_label: str | None = Field(default=None, description="The link's label (a campaign's name)")
    created_at: str = Field(description="When it signed up")
    flagged_at: str | None = Field(default=None, description="When the account was flagged as abusive, if ever")


class ReferralLinkPage(WireModel):
    """One page of GET /admin/referrals/links."""

    items: list[ReferralLinkInfo] = Field(description="This page's links, newest first")
    next_cursor: str | None = Field(default=None, description="Pass as `before` for the next page; None on the last")
    total: int = Field(description="Links the filters keep, across every page")


class ReferralSignupPage(WireModel):
    """One page of GET /admin/referrals/signups."""

    items: list[ReferralSignupInfo] = Field(description="This page's signups, newest first")
    next_cursor: str | None = Field(default=None, description="Pass as `before` for the next page; None on the last")
    total: int = Field(description="Signups the filters keep, across every page")


class ReferralRequestPage(WireModel):
    """One page of GET /admin/referrals/requests."""

    items: list[ReferralRequestInfo] = Field(description="This page's requests, newest first")
    next_cursor: str | None = Field(default=None, description="Pass as `before` for the next page; None on the last")
    total: int = Field(description="Requests the filters keep, across every page")
    counts: dict[str, int] = Field(
        default_factory=dict, description="How many requests are in each state: new, granted, ignored, declined"
    )


class SignupCodeCreated(WireModel):
    """The one response that carries a signup code's plaintext (POST /admin/signup-codes)."""

    id: str = Field(description="The row id")
    code: SecretStr = Field(description="The plaintext code; shown once, never stored")
    invite_url: str = Field(description="The signup code's link to email: <accounts origin>/invite/<code>")
    email: str = Field(description="The address the code was issued to (lowercased)")
    plan_name: str | None = Field(default=None, description="Plan pinned for redemption, if any")
    expires_at: str | None = Field(default=None, description="When it stops redeeming; None never expires")
    revoked_count: int = Field(default=0, description="Older active codes for the email this mint revoked")


class ShareResponseKind(WireEnum):
    """What a recipient said about a share."""

    ACCEPTED = auto()
    DECLINED = auto()
    REPORTED = auto()
    UNKNOWN = auto()


class SharedWithMeMatch(WireModel):
    """One share naming the caller, as a client's change detection compares it: the listing is refetched when the set differs."""

    share_key: str = Field(description="The share's durable key")
    version: int = Field(description="The share's listing version, advanced by every write that changes the listing")
    response: ShareResponseKind | None = Field(default=None, description="The caller's current response, if any")
    is_visited: bool = Field(default=False, description="Whether the caller has an authorized visit on the share")


class SyncWorkspaceRecord(WireModel):
    """Wire form of one synced workspace record (transport-only; the plugin never decrypts).

    Mirrors the connector's ``WorkspaceRecordModel``: plaintext metadata plus
    the base64 of the client-side-encrypted secrets blob. ``state`` is passed
    through as its lowercase wire string -- the producing (minds) and
    validating (connector) ends own the vocabulary.
    """

    host_id: str = Field(description="Host the workspace is on (PK with the account)")
    agent_id: str = Field(description="Logical workspace id (one ACTIVE record per agent_id)")
    display_name: str = Field(default="", description="Workspace display name")
    color: str | None = Field(default=None, description="Workspace accent color (#rrggbb)")
    provider_kind: str = Field(
        description=(
            "The mngr provider *instance* name the workspace is discovered under on its hosting device "
            "(e.g. 'docker', 'lima', or 'imbue_cloud_<account-slug>' for cloud rows -- the server's "
            "lease-time stub derives the same name from the account email)"
        )
    )
    hosting_device_id: str | None = Field(
        default=None, description="Install that hosts a local workspace (None for cloud rows)"
    )
    device_label: str = Field(default="", description="Human-readable device name")
    state: str = Field(description="Lifecycle state: 'active' or 'destroyed' (tombstone)")
    restored_from_host_id: str | None = Field(default=None, description="Lineage link for restored workspaces")
    backup_bucket: str | None = Field(
        default=None,
        description=(
            "Full R2 bucket name holding this workspace's backups. Sent on pushes by backup "
            "provisioning; servers begin serving it back once the pre-tolerant strict client "
            "fleet is out of the support window (absent until then)."
        ),
    )
    encrypted_secrets: str | None = Field(
        default=None, description="Base64 of the client-encrypted secrets blob (opaque here)"
    )
    revision: int = Field(description="Per-row monotonic revision; pushes are CAS on this")
    record_format: int = Field(
        default=1,
        description=(
            "Semantic format of the record (missing = 1). A client whose SUPPORTED_RECORD_FORMAT is "
            "below this treats the record as read-only; the server rejects pushes carrying a value "
            "below the stored row's (409 record_format_too_new)."
        ),
    )
    created_at: str = Field(default="", description="Server timestamp (response only)")
    updated_at: str = Field(default="", description="Server timestamp (response only)")
    destroyed_at: str | None = Field(
        default=None,
        description=(
            "Server tombstone stamp (response only; set while state is 'destroyed'). Passed through so "
            "clients can age destroyed workspaces' backups against the server's clock."
        ),
    )


class SyncWorkspaceRecordPush(SyncWorkspaceRecord):
    """A workspace record as a push sends it: the record, and the key its encrypted part was sealed under.

    The connector never stores or answers the added member, so it is kept off
    the record that answers are parsed into.
    """

    sealing_key_check: str | None = Field(
        default=None,
        description=(
            "Base64 of the check value of the key ``encrypted_secrets`` was sealed under (opaque here). The "
            "connector refuses a push that names a key other than the account's (409 key_not_current)."
        ),
    )


class SyncRecordsListing(WireModel):
    """GET /sync/records: the caller's records plus the workspace ids of their active shares.

    Assembled by the client from the listing body (the records are parsed
    entry by entry, so one unparseable row never empties the listing), not
    validated from it directly.
    """

    records: tuple[SyncWorkspaceRecord, ...] = Field(default=(), description="Every workspace record of the caller")
    shared_agent_ids: tuple[str, ...] = Field(
        default=(),
        description=(
            "The agent_id (workspace id) of every record whose workspace the caller actively shares; "
            "empty against a connector too old to report it"
        ),
    )
    shared_with_me_matches: tuple[SharedWithMeMatch, ...] | None = Field(
        default=None,
        description=(
            "The caller's shared-with-me match set (specs/shared-with-me, section 4.4): the key, listing version, "
            "and the caller's own standing of every share naming them; None against a connector too old to "
            "report it, or when the connector could not compute it"
        ),
    )


class SyncKeyBundle(WireModel):
    """Wire form of the per-account password-wrapped data key (transport-only)."""

    kdf_salt: str = Field(description="Base64 argon2id salt")
    kdf_time_cost: int = Field(description="argon2id iteration count")
    kdf_memory_kib: int = Field(description="argon2id memory (KiB)")
    kdf_parallelism: int = Field(description="argon2id lane count")
    wrapped_dek: str = Field(description="Base64 password-wrapped DEK (opaque here)")
    key_epoch: int = Field(description="Bumped only on compromise recovery")
    key_check: str | None = Field(
        default=None,
        description=(
            "Base64 of the check value of the data key the bundle wraps (opaque here). The connector leaves it "
            "out of a bundle that carries none, and a bundle stored without it is stored with none."
        ),
    )
    updated_at: str = Field(default="", description="Server timestamp (response only)")


class SyncDefaultKey(WireModel):
    """What ``GET /sync/default-key`` answers: the data key of an account that has no master password."""

    default_key: SecretStr = Field(description="Base64 of the 32-byte key the connector derives for the account")


class SyncSealedRecordBlob(WireModel):
    """One workspace record that holds an encrypted part, as ``GET /sync/sealed-blobs`` lists it."""

    workspace_id: str = Field(description="The record's workspace id (its agent_id), which a rekey names it by")
    revision: int = Field(description="The record's revision")
    provider_kind: str = Field(
        description="The record's provider, which says whether a master password must protect its encrypted part"
    )
    encrypted_secrets: str = Field(description="Base64 of the encrypted part, as stored (opaque here)")


class SyncSealedDocumentBlob(WireModel):
    """One account document that holds an encrypted payload, as ``GET /sync/sealed-blobs`` lists it."""

    kind: str = Field(description="The document's kind")
    doc_id: str = Field(description="The document's id within its kind")
    revision: int = Field(description="The document's revision")
    encrypted_payload: str = Field(description="Base64 of the encrypted payload, as stored (opaque here)")


class SyncSealedBlobs(WireModel):
    """What ``GET /sync/sealed-blobs`` answers: every sealed blob the account holds, which is what a rekey must list.

    Both members are required and parsed whole: an entry dropped from the
    listing would be a row a rekey leaves out.
    """

    records: tuple[SyncSealedRecordBlob, ...] = Field(
        description="Every record that holds an encrypted part, destroyed ones included"
    )
    documents: tuple[SyncSealedDocumentBlob, ...] = Field(
        description="Every document that holds an encrypted payload, of every kind"
    )


class SyncRekeyedRecord(WireModel):
    """A record whose encrypted part a rekey replaced."""

    workspace_id: str = Field(description="The record's workspace id")
    revision: int = Field(description="The record's revision after the rekey")


class SyncRekeyedDocument(WireModel):
    """A document whose payload a rekey replaced."""

    kind: str = Field(description="The document's kind")
    doc_id: str = Field(description="The document's id within its kind")
    revision: int = Field(description="The document's revision after the rekey")


class SyncRekeyResult(WireModel):
    """What ``POST /sync/rekey`` answers: the rows whose blob it replaced, each at the revision it now has."""

    records: tuple[SyncRekeyedRecord, ...] = Field(description="The records whose encrypted part was replaced")
    documents: tuple[SyncRekeyedDocument, ...] = Field(description="The documents whose payload was replaced")


class DefaultKeyRotationSweepBatch(WireModel):
    """What ``POST /admin/sweep/default-key-rotation`` answers: what one batch of the rotation sweep did."""

    accounts_examined: int = Field(description="Accounts the batch took up, failed ones included")
    accounts_failed: int = Field(description="Accounts whose parts could not be sealed again and were left as stored")
    parts_resealed: int = Field(description="Encrypted parts sealed again under the current default key")
    parts_left: int = Field(description="Encrypted parts the previous default key does not open, left as stored")
    next_after_user_id: str | None = Field(
        description="The account id the next batch is asked to start after; null once no account is left"
    )


class SyncDocument(WireModel):
    """Wire form of one per-account document (transport-only; the plugin never decrypts or interprets).

    Mirrors the connector's ``AccountDocumentModel``: a plaintext ``metadata``
    object plus the base64 of the client-encrypted payload, keyed by
    ``(kind, doc_id)`` within the account. ``state`` is passed through as its
    lowercase wire string -- the producing (minds) and validating (connector)
    ends own the vocabulary.
    """

    kind: str = Field(description="Document kind, e.g. 'connection' (lowercase letters and underscores)")
    doc_id: str = Field(description="Document id within its kind")
    metadata: dict[str, Any] = Field(
        description=(
            "Plaintext JSON object the server stores whole and never interprets. Required: a push sends only "
            "the fields set on the document and the server replaces the stored object whole, so an unset "
            "value would wipe it."
        )
    )
    encrypted_payload: str | None = Field(
        default=None,
        description=(
            "Base64 of the client-encrypted payload (opaque here). Omitted from a push, the server keeps "
            "the stored blob; sent as null, it clears it."
        ),
    )
    state: str = Field(description="Lifecycle state: 'active' or 'deleted' (tombstone)")
    revision: int = Field(description="Per-row monotonic revision; pushes are CAS on this (a new row is 1)")
    document_format: int = Field(
        default=1,
        description=(
            "Semantic format of the document (missing = 1). A client whose SUPPORTED_DOCUMENT_FORMAT is "
            "below this treats the document as read-only; the server rejects pushes carrying a value "
            "below the stored row's (409 document_format_too_new)."
        ),
    )
    created_at: str = Field(default="", description="Server timestamp (response only)")
    updated_at: str = Field(default="", description="Server timestamp (response only)")
    deleted_at: str | None = Field(
        default=None, description="Server tombstone stamp (response only; set while state is 'deleted')"
    )


class SyncDocumentPush(SyncDocument):
    """An account document as a push sends it: the document, and the key its payload was sealed under.

    The connector never stores or answers the added member, so it is kept off
    the document that answers are parsed into.
    """

    sealing_key_check: str | None = Field(
        default=None,
        description=(
            "Base64 of the check value of the key ``encrypted_payload`` was sealed under (opaque here). The "
            "connector refuses a push that names a key other than the account's (409 key_not_current)."
        ),
    )


class ShareStatus(WireEnum):
    """Where a share listed for its recipient stands (specs/shared-with-me/spec.md, section 4.5)."""

    INVITED = auto()
    ACCEPTED = auto()
    DECLINED = auto()
    UNKNOWN = auto()


class ShareGrantedVia(WireEnum):
    """The kind of grant that admits a recipient: by account id, by verified email, or by its domain."""

    USER = auto()
    EMAIL = auto()
    DOMAIN = auto()
    UNKNOWN = auto()


class SharedWithMeTarget(WireModel):
    """One target of a shared workspace the recipient may open."""

    app: str = Field(description="The app; system_interface for the whole workspace")
    display_name: str | None = Field(default=None, description="The name a person reads; None when never pushed")
    link: str | None = Field(
        default=None, description="The target's share URL; None when the workspace has no address yet"
    )
    granted_via: ShareGrantedVia = Field(description="The strongest kind of grant admitting the recipient to it")
    is_granted_as_app: bool = Field(
        default=False, description="Whether a grant names this app itself, beside any whole-workspace grant"
    )


class SharedWithMeShare(WireModel):
    """One share whose grants name the caller, as ``GET /shares/shared-with-me`` lists it."""

    host_id: str = Field(description="The share's host id")
    workspace_id: str | None = Field(default=None, description="The share's workspace id; None on a legacy row")
    share_key: str = Field(description="The share's durable key: the workspace id, else the host id")
    workspace_domain: str = Field(description="The share's bare workspace domain")
    workspace_name: str | None = Field(
        default=None, description="The workspace's display name; None when never pushed"
    )
    owner: UserIdentity = Field(description="The owner's identity record")
    status: ShareStatus = Field(description="Where the share stands for the caller")
    granted_via: ShareGrantedVia = Field(description="The strongest kind of grant admitting the caller anywhere")
    last_seen_at: str | None = Field(default=None, description="When the share's tunnel was last seen alive")
    latest_grant_at: str = Field(description="When the newest open grant naming the caller was observed")
    first_visited_at: str | None = Field(default=None, description="The caller's first authorized visit")
    last_visited_at: str | None = Field(default=None, description="The caller's latest authorized visit")
    targets: tuple[SharedWithMeTarget, ...] = Field(
        default=(), description="What the caller may open, the shell first"
    )


class SharedWithMeListing(WireModel):
    """What ``GET /shares/shared-with-me`` answers; assembled by the client entry by entry."""

    matches: tuple[SharedWithMeMatch, ...] = Field(default=(), description="The match set the listing was built from")
    shares: tuple[SharedWithMeShare, ...] = Field(default=(), description="Newest grant first")


class SharedWithMeMatches(WireModel):
    """What ``GET /shares/shared-with-me/matches`` answers."""

    matches: tuple[SharedWithMeMatch, ...] = Field(default=(), description="The caller's match set")


class ShareResponseResult(WireModel):
    """What the response routes of ``/shares/shared-with-me/{host_id}/response`` answer."""

    host_id: str = Field(description="The share's host id")
    share_key: str = Field(description="The share's durable key")
    response: ShareResponseKind | None = Field(default=None, description="The recorded response; None once cleared")


class BrowserSessionCode(WireModel):
    """What ``POST /auth/browser-session-code`` answers: the single-use code of the reverse device handoff."""

    code: SecretStr = Field(description="The code the embedded browser redeems at GET /accounts/session")
    expires_in_seconds: int = Field(description="How long the code stays redeemable")
